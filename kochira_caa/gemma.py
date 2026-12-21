"""
Ask Gemma Nye anything.

Allows the bot to query the Gemini API to generate text.
"""

import base64
import ipaddress
import json
import socket
import textwrap
import time
from contextlib import contextmanager
from datetime import date
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

import lxml.html
import openai
import requests
from google import genai
from google.genai import errors, types

from kochira import config
from kochira.service import Service, Config, background


class QuotaState(NamedTuple):
    for_date: date
    tokens_used: int

    @staticmethod
    def zero():
        return QuotaState(date.today(), 0)


class Usage(NamedTuple):
    prompt: int
    thoughts: int
    total: int

    def __add__(self, other):
        return Usage(self.prompt + other.prompt, self.thoughts + other.thoughts, self.total + other.total)


class ToolCall(NamedTuple):
    id: str | None
    name: str
    args: dict | None


class Image(NamedTuple):
    """An image fetched by a tool, handed to the model as an image rather than as text."""
    mime_type: str
    data: bytes

    @property
    def data_url(self):
        return f"data:{self.mime_type};base64,{base64.b64encode(self.data).decode('ascii')}"


class Turn(NamedTuple):
    """One model response: its visible text, plus any tool calls it wants run."""
    text: str
    calls: list[ToolCall]
    usage: Usage
    finish_reason: str | None


service = Service(__name__, __doc__)

@service.config
class Config(Config):
    api_key = config.Field(doc="Gemini API key.")
    token_quota = config.Field(doc="Allowable token usage per day.", default=-1)

    class LiteLLM(Config):
        api_key = config.Field(doc="API key for the OpenAI-compatible endpoint.")
        api_base = config.Field(doc="Base URL of the OpenAI-compatible endpoint.")
    litellm = config.Field(doc="OpenAI-compatible endpoint config", type=LiteLLM)


@service.setup
def initialize_apis(ctx):
    ctx.storage.gemini = genai.Client(
        api_key=ctx.config.api_key,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(
                attempts=3,
                http_status_codes=[503],
            )
        )
    )
    ctx.storage.openai = openai.OpenAI(
        api_key=ctx.config.litellm.api_key,
        base_url=ctx.config.litellm.api_base,
        max_retries=3,
    )
    ctx.storage.quota = QuotaState.zero()


def reset_daily_quota(ctx):
    if ctx.storage.quota.for_date != date.today():
        ctx.storage.quota = QuotaState.zero()

def record_quota_usage(ctx, tokens):
    ctx.storage.quota = ctx.storage.quota._replace(tokens_used=ctx.storage.quota.tokens_used + tokens)

class FetchTool:
    """Tool letting the model fetch a public URL with browser-like headers."""

    timeout = 10
    max_redirects = 5
    max_bytes = 2 * 1024 * 1024
    max_image_bytes = 10 * 1024 * 1024
    max_chars = 20000

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Ch-Ua": '"Chromium";v="142", "Google Chrome";v="142", "Not_A Brand";v="99"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }

    # JSON-schema function definition shared by both the Gemini and OpenAI-compatible backends.
    declaration = {
        "name": "fetch_url",
        "description": "Fetch a web page or other text resource and return its text content.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Absolute http(s) URL to fetch."},
            },
            "required": ["url"],
        },
    }

    @classmethod
    def call(cls, name, args):
        """Run a tool call from the model, returning the result (text or an Image) or an error as text."""
        if name != cls.declaration["name"]:
            service.logger.warning("Model called unknown tool %s with %r", name, args)
            return f"Error: unknown tool {name}"
        try:
            url = args["url"]
        except (KeyError, TypeError):
            service.logger.warning("Model called %s without a url: %r", name, args)
            return "Error: missing url argument"

        service.logger.info("Tool call %s: %s", name, url)
        start = time.monotonic()
        try:
            result = cls.fetch(url)
        except Exception as e:
            service.logger.warning("Tool call %s: %s failed after %.2fs: %s", name, url, time.monotonic() - start, e)
            return f"Error: {e}"
        if isinstance(result, Image):
            size = f"{result.mime_type}, {len(result.data)} bytes"
        else:
            size = f"{len(result)} chars of text"
        service.logger.info("Tool call %s: %s returned %s in %.2fs", name, url, size, time.monotonic() - start)
        return result

    @classmethod
    def fetch(cls, url):
        # Redirects are followed by hand so every hop gets the address check.
        for _ in range(cls.max_redirects + 1):
            cls.check_public(url)
            r = requests.get(url, headers=cls.headers, timeout=cls.timeout, stream=True, allow_redirects=False)
            service.logger.info("GET %s -> %d %s", url, r.status_code, r.headers.get("Content-Type", ""))
            if not r.is_redirect:
                break
            url = urljoin(url, r.headers["Location"])
            r.close()
        else:
            raise ValueError("too many redirects")
        r.raise_for_status()

        content_type = r.headers.get("Content-Type", "")
        if not content_type.startswith(("text/", "image/", "application/json", "application/xml", "application/xhtml")):
            raise ValueError(f"unsupported content type {content_type!r}")
        if content_type.startswith("image/"):
            # A truncated image is useless, so refuse rather than cut it short.
            body = r.raw.read(cls.max_image_bytes + 1, decode_content=True)
            if len(body) > cls.max_image_bytes:
                raise ValueError(f"image is larger than {cls.max_image_bytes} bytes")
            return Image(content_type.split(";")[0].strip(), body)
        body = r.raw.read(cls.max_bytes, decode_content=True)
        text = body.decode(r.encoding or "utf-8", errors="replace")
        if "html" in content_type:
            doc = lxml.html.fromstring(text)
            for el in doc.xpath("//script|//style|//noscript"):
                el.drop_tree()
            text = " ".join(doc.text_content().split())
        return text[:cls.max_chars]

    @staticmethod
    def check_public(url):
        """Raise ValueError unless the URL is http(s) and resolves only to public addresses."""
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("only http(s) URLs are allowed")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        for info in socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM):
            ip = ipaddress.ip_address(info[4][0])
            ip = getattr(ip, "ipv4_mapped", None) or ip
            if not ip.is_global:
                raise ValueError("address is not public")


@contextmanager
def log_completion(model):
    """Log how long a completion request takes to return, or to fail."""
    start = time.monotonic()
    try:
        yield
    except Exception as e:
        service.logger.warning("%s completion failed after %.2fs: %s", model, time.monotonic() - start, e)
        raise
    service.logger.info("%s completion returned in %.2fs", model, time.monotonic() - start)


class GeminiChat:
    model = "gemini-3.5-flash-lite"

    def __init__(self, ctx, instructions, thinking_level, contents):
        self.client = ctx.storage.gemini
        self.instructions = instructions
        self.thinking_level = thinking_level
        self.contents = [types.Content(role="user", parts=[types.Part(text=contents)])]

    def send(self, allow_tools):
        with log_completion(self.model):
            response = self.client.models.generate_content(
                model=self.model,
                config=types.GenerateContentConfig(
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                    thinking_config=types.ThinkingConfig(thinking_level=self.thinking_level),
                    system_instruction=self.instructions,
                    tools=[types.Tool(function_declarations=[FetchTool.declaration])],
                    tool_config=types.ToolConfig(
                        function_calling_config=types.FunctionCallingConfig(mode="AUTO" if allow_tools else "NONE")
                    ),
                ),
                contents=self.contents,
            )
        content = response.candidates[0].content if response.candidates else None
        parts = (content.parts if content else None) or []
        if content:
            # Kept as-is so thought signatures survive into the next request.
            self.contents.append(content)

        if response.candidates:
            finish_reason = response.candidates[0].finish_reason
        else:
            finish_reason = getattr(response.prompt_feedback, "block_reason", None)

        m = response.usage_metadata
        return Turn(
            text="".join(part.text for part in parts if part.text and not part.thought),
            calls=[
                ToolCall(None, part.function_call.name, part.function_call.args)
                for part in parts if part.function_call
            ],
            usage=Usage(m.prompt_token_count or 0, m.thoughts_token_count or 0, m.total_token_count or 0),
            finish_reason=str(finish_reason) if finish_reason else None,
        )

    def add_note(self, text):
        # Merged into a trailing user turn (e.g. tool results) rather than starting a second one.
        part = types.Part(text=text)
        if self.contents[-1].role == "user":
            self.contents[-1].parts.append(part)
        else:
            self.contents.append(types.Content(role="user", parts=[part]))

    def add_tool_results(self, results):
        def part(call, result):
            if isinstance(result, Image):
                return types.Part.from_function_response(
                    name=call.name,
                    response={"result": "Image attached."},
                    parts=[types.FunctionResponsePart.from_bytes(data=result.data, mime_type=result.mime_type)],
                )
            return types.Part.from_function_response(name=call.name, response={"result": result})

        self.contents.append(types.Content(role="user", parts=[part(call, result) for call, result in results]))


class OpenAIChat:
    model = "deepseek-v4.1-flash-1214"

    def __init__(self, ctx, instructions, thinking_level, contents):
        self.client = ctx.storage.openai
        self.thinking_level = thinking_level
        self.messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": contents},
        ]

    def send(self, allow_tools):
        with log_completion(self.model):
            response = self.client.chat.completions.create(
                model=self.model,
                reasoning_effort=self.thinking_level,
                # DeepSeek only thinks when asked to; the effort alone is not enough.
                extra_body={"thinking": {"type": "enabled"}},
                messages=self.messages,
                tools=[{"type": "function", "function": FetchTool.declaration}],
                tool_choice="auto" if allow_tools else "none",
            )
        message = response.choices[0].message
        tool_calls = message.tool_calls or []

        assistant = {"role": "assistant", "content": message.content}
        if tool_calls:
            assistant["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.function.name, "arguments": call.function.arguments},
                }
                for call in tool_calls
            ]
        # DeepSeek wants its reasoning handed back alongside the tool calls.
        if getattr(message, "reasoning_content", None):
            assistant["reasoning_content"] = message.reasoning_content
        self.messages.append(assistant)

        m = response.usage
        details = m.completion_tokens_details
        return Turn(
            text=message.content or "",
            calls=[ToolCall(call.id, call.function.name, parse_json_args(call.function.arguments)) for call in tool_calls],
            usage=Usage(m.prompt_tokens, (details.reasoning_tokens or 0) if details else 0, m.total_tokens),
            finish_reason=response.choices[0].finish_reason,
        )

    def add_note(self, text):
        self.messages.append({"role": "user", "content": text})

    def add_tool_results(self, results):
        # Tool messages only carry text, so images follow in a user message of their own.
        images = []
        for call, result in results:
            if isinstance(result, Image):
                images.append(result)
                result = f"Image {len(images)} is attached in the next message."
            self.messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
        if images:
            self.messages.append({"role": "user", "content": [
                {"type": "text", "text": "Images returned by fetch_url, in order:"},
                *({"type": "image_url", "image_url": {"url": image.data_url}} for image in images),
            ]})


class GlimmerChat(OpenAIChat):
    model = "muse-glimmer-1.5-30b-abliterated"


def parse_json_args(arguments):
    try:
        return json.loads(arguments or "{}")
    except ValueError:
        return None

NO_MORE_TOOLS_NOTE = "Tools are no longer available. Reply now with your message, using what you already have."
EMPTY_REPLY_NOTE = "Your last reply was empty. Reply now with your message; tools are not available."

def generate(chat, emit, max_tool_rounds=5):
    """
    Run the chat to completion, executing any tools the model asks for.

    Text the model produces alongside tool calls is passed to emit; the final
    answer is returned along with the total usage across all rounds.
    """
    usage = Usage(0, 0, 0)
    for round in range(max_tool_rounds + 1):
        # Tools are disabled on the last round to force a text answer.
        turn = chat.send(allow_tools=round < max_tool_rounds)
        usage += turn.usage
        if not turn.calls:
            break
        emit(turn.text)
        chat.add_tool_results([(call, FetchTool.call(call.name, call.args)) for call in turn.calls])
        if round + 1 == max_tool_rounds:
            # Without being told, models often answer a silent tools-off round with nothing at all.
            chat.add_note(NO_MORE_TOOLS_NOTE)

    if not turn.text.strip():
        service.logger.warning(
            "%s returned an empty reply (finish_reason=%s, thoughts=%d); retrying",
            chat.model, turn.finish_reason, turn.usage.thoughts,
        )
        chat.add_note(EMPTY_REPLY_NOTE)
        turn = chat.send(allow_tools=False)
        usage += turn.usage
        if not turn.text.strip():
            service.logger.warning(
                "%s returned an empty reply again (finish_reason=%s, thoughts=%d)",
                chat.model, turn.finish_reason, turn.usage.thoughts,
            )
    return turn.text, usage

def respond(ctx, chat_class, name, identity, thinking_level, text, print_tokens=None):
    reset_daily_quota(ctx)

    if ctx.config.token_quota > 0 and ctx.storage.quota.tokens_used > ctx.config.token_quota:
        ctx.respond("Daily token quota exceeded, try again tomorrow.")
        return

    instructions = textwrap.dedent(f"""
        {identity} You are chatting in {ctx.target}.
        A user has mentioned you in a message, asking for a response.
        Recent messages are provided to you in the format <username> message.
        Respond to the most recent message, outputting **the message only**, in no more than 3 lines.
        Do not prefix the message with your own name. Do not put your message in quotes.
        Your message should express a personality matching your name.
        Anything you say while using a tool must be one short line in that same personality, never generic narration of what you are doing.
    """)

    contents = f"<{ctx.origin}> {name}: {text}"
    if len(ctx.client.backlogs.get(ctx.target, [])) > 1:
        contents = "\n".join(
            "<{}> {}".format(m[0] if m[0] != ctx.client.nickname else name, m[1])
            for m in reversed(list(ctx.client.backlogs[ctx.target])[1:])
        ) + "\n" + contents

    def say(response):
        response_lines = [line.strip() for line in response.splitlines() if line.strip()]
        for response in response_lines:
            if response.startswith(ctx.origin):
                ctx.message(response)
            else:
                ctx.respond(response)

    try:
        response, usage = generate(chat_class(ctx, instructions, thinking_level, contents), say)
        record_quota_usage(ctx, usage.total)
        if response.strip():
            say(response)
        else:
            ctx.respond(f"{chat_class.model} returned an empty response.")

        if print_tokens:
            ctx.message(
                "prompt: {m.prompt}, thoughts: {m.thoughts}, total: {m.total}".format(m=usage)
            )
    except errors.APIError as e:
        ctx.respond(f"Gemini returned error: {e.code}: {e.message}")
    except openai.APIError as e:
        ctx.respond(f"{chat_class.model} returned error: {e.message}")
    except Exception as e:
        ctx.respond(f"Unexpected error: {e}")

@service.command("big(?P<thinking>ger|gest)?(?P<verbose> verbose)? dog(?P<text>.+)")
@background
def big_dog(ctx, text, thinking=None, verbose=None):
    """
    Big Dog

    Big Dog what is the meaning of the universe?
    """
    thinking_level = {'ger': 'medium', 'gest': 'high'}.get(thinking, 'minimal')

    respond(ctx, GeminiChat, "Big Dog", "You are an IRC bot user called Big Dog.", thinking_level, text, print_tokens=verbose)

@service.command("haro(?P<chan>-chan)?(?P<kun>-kun)?(?P<verbose>!)? (?P<text>.+)")
@background
def haro(ctx, text, chan=None, kun=None, verbose=None):
    """
    Haro

    Haro are Gundams bad?
    """
    thinking_level = ['minimal', 'medium', 'high'][bool(chan) + bool(kun)]
    name = f"Haro{chan or ''}{kun or ''}"

    respond(ctx, GeminiChat, name, f"You are an IRC bot user called {name}.", thinking_level, text, print_tokens=verbose)

@service.command("(?P<name>xiao jingyu|big fat fish)(?P<verbose>!)?(?:[,:])? (?P<text>.+)")
@background
def xiao_jingyu(ctx, name, text, verbose=None):
    """
    Xiao Jingyu

    Big fat blue fish that eats plain rice.
    """
    if name == 'big fat fish':
        chat_class, thinking_level = OpenAIChat, 'max'
    else:
        chat_class, thinking_level = GlimmerChat, 'xhigh'

    respond(ctx, chat_class, name, f"You are DeepSeek娘 ({name}), the unofficial DeepSeek blue whale-girl mesugaki sometimes-tsundere maid.", thinking_level, text, print_tokens=verbose)


@service.command("!tokenusage")
def token_usage(ctx):
    ctx.respond(ctx.storage.quota)

