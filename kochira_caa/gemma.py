"""
Ask Gemma Nye anything.

Allows the bot to query the Gemini API to generate text.
"""

import ipaddress
import json
import logging
import socket
import textwrap
from datetime import date
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

import litellm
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


class Turn(NamedTuple):
    """One model response: its visible text, plus any tool calls it wants run."""
    text: str
    calls: list[ToolCall]
    usage: Usage


service = Service(__name__, __doc__)

@service.config
class Config(Config):
    api_key = config.Field(doc="Gemini API key.")
    token_quota = config.Field(doc="Allowable token usage per day.", default=-1)

    class LiteLLM(Config):
        api_key = config.Field(doc="LiteLLM API key.")
        api_base = config.Field(doc="LiteLLM API base URL.")
    litellm = config.Field(doc="LiteLLM config", type=LiteLLM)


@service.setup
def initialize_apis(ctx):
    litellm.suppress_debug_info = True

    # Clear LiteLLM's default stream handlers to prevent duplicate log entries.
    for name in ("LiteLLM", "LiteLLM Proxy", "LiteLLM Router"):
        logging.getLogger(name).handlers.clear()
    litellm_logger = logging.getLogger("LiteLLM")

    def _strip_litellm_msg(record):
        record.msg = str(record.msg).strip()
        return True

    # Replace rather than stack the filter when the service is reloaded.
    for f in list(litellm_logger.filters):
        if getattr(f, "__name__", None) == _strip_litellm_msg.__name__:
            litellm_logger.removeFilter(f)
    litellm_logger.addFilter(_strip_litellm_msg)

    ctx.storage.gemini = genai.Client(
        api_key=ctx.config.api_key,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(
                attempts=3,
                http_status_codes=[503],
            )
        )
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

    # JSON-schema function definition shared by both the Gemini and LiteLLM backends.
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
        """Run a tool call from the model, returning the result or an error as text."""
        if name != cls.declaration["name"]:
            return f"Error: unknown tool {name}"
        try:
            url = args["url"]
        except (KeyError, TypeError):
            return "Error: missing url argument"
        try:
            return cls.fetch(url)
        except Exception as e:
            return f"Error: {e}"

    @classmethod
    def fetch(cls, url):
        # Redirects are followed by hand so every hop gets the address check.
        for _ in range(cls.max_redirects + 1):
            cls.check_public(url)
            r = requests.get(url, headers=cls.headers, timeout=cls.timeout, stream=True, allow_redirects=False)
            if not r.is_redirect:
                break
            url = urljoin(url, r.headers["Location"])
            r.close()
        else:
            raise ValueError("too many redirects")
        r.raise_for_status()

        content_type = r.headers.get("Content-Type", "")
        if not content_type.startswith(("text/", "application/json", "application/xml", "application/xhtml")):
            raise ValueError(f"unsupported content type {content_type!r}")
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


class GeminiChat:
    def __init__(self, ctx, instructions, thinking_level, contents):
        self.client = ctx.storage.gemini
        self.instructions = instructions
        self.thinking_level = thinking_level
        self.contents = [types.Content(role="user", parts=[types.Part(text=contents)])]

    def send(self, allow_tools):
        response = self.client.models.generate_content(
            model="gemini-3.5-flash-lite",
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

        m = response.usage_metadata
        return Turn(
            text="".join(part.text for part in parts if part.text and not part.thought),
            calls=[
                ToolCall(None, part.function_call.name, part.function_call.args)
                for part in parts if part.function_call
            ],
            usage=Usage(m.prompt_token_count or 0, m.thoughts_token_count or 0, m.total_token_count or 0),
        )

    def add_tool_results(self, results):
        self.contents.append(types.Content(role="user", parts=[
            types.Part.from_function_response(name=call.name, response={"result": result})
            for call, result in results
        ]))


class LiteLLMChat:
    def __init__(self, ctx, instructions, thinking_level, contents):
        self.config = ctx.config.litellm
        self.thinking_level = thinking_level
        self.messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": contents},
        ]

    def send(self, allow_tools):
        response = litellm.completion(
            model="deepseek/deepseek-v4.1-flash-1017",
            base_url=self.config.api_base,
            api_key=self.config.api_key,
            reasoning_effort=self.thinking_level,
            drop_params=True,
            num_retries=3,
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
        )

    def add_tool_results(self, results):
        self.messages.extend(
            {"role": "tool", "tool_call_id": call.id, "content": result}
            for call, result in results
        )


def parse_json_args(arguments):
    try:
        return json.loads(arguments or "{}")
    except ValueError:
        return None

def generate(chat, emit, max_tool_rounds=3):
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
        Respond to the most recent message, outputting the message only, in no more than 3 lines, preferably 1.
        Do not prefix the message with your own name.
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
        response = response.strip()
        if not response:
            return
        if response.startswith(ctx.origin):
            ctx.message(response)
        else:
            ctx.respond(response)

    try:
        response, usage = generate(chat_class(ctx, instructions, thinking_level, contents), say)
        record_quota_usage(ctx, usage.total)
        say(response)

        if print_tokens:
            ctx.message(
                "prompt: {m.prompt}, thoughts: {m.thoughts}, total: {m.total}".format(m=usage)
            )
    except errors.APIError as e:
        ctx.respond(f"Gemini returned error: {e.code}: {e.message}")
    except openai.APIError as e:
        ctx.respond(f"LiteLLM returned error: {e.message}")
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

@service.command("(?P<name>xiao jingyu|big fat fish)(?P<verbose>!)? (?P<text>.+)")
@background
def xiao_jingyu(ctx, name, text, verbose=None):
    """
    Xiao Jingyu

    Big fat blue fish that eats plain rice.
    """
    thinking_level = 'max' if name == 'big fat fish' else 'medium'

    respond(ctx, LiteLLMChat, name, f"You are DeepSeek娘 (IRC handle: {name}).", thinking_level, text, print_tokens=verbose)


@service.command("!tokenusage")
def token_usage(ctx):
    ctx.respond(ctx.storage.quota)

