"""
Ask Gemma Nye anything.

Allows the bot to query the Gemini API to generate text.
"""

import textwrap
from datetime import date
from typing import NamedTuple

import litellm
import openai
from google import genai
from google.genai import errors, types

from kochira import config
from kochira.service import Service, Config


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

def config_with_instructions(system_instruction, thinking_level):
    return types.GenerateContentConfig(
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        thinking_config=types.ThinkingConfig(thinking_level=thinking_level),
        system_instruction=system_instruction,
    )

def generate_gemini(ctx, instructions, thinking_level, contents):
    response = ctx.storage.gemini.models.generate_content(
        model="gemini-3.5-flash-lite",
        config=config_with_instructions(instructions, thinking_level),
        contents=contents,
    )
    m = response.usage_metadata
    return response.text, Usage(m.prompt_token_count, m.thoughts_token_count, m.total_token_count)

def generate_litellm(ctx, instructions, thinking_level, contents):
    response = litellm.completion(
        model="deepseek/deepseek-v4.1-flash-1017",
        base_url=ctx.config.litellm.api_base,
        api_key=ctx.config.litellm.api_key,
        reasoning_effort=thinking_level,
        drop_params=True,
        num_retries=3,
        messages=[
            {"role": "system", "content": instructions},
            {"role": "user", "content": contents},
        ],
    )
    m = response.usage
    details = m.completion_tokens_details
    thoughts_tokens = details.reasoning_tokens if details is not None else 0
    return response.choices[0].message.content, Usage(m.prompt_tokens, thoughts_tokens, m.total_tokens)

def respond(ctx, name, text, generate, print_tokens=None):
    reset_daily_quota(ctx)

    if ctx.config.token_quota > 0 and ctx.storage.quota.tokens_used > ctx.config.token_quota:
        ctx.respond("Daily token quota exceeded, try again tomorrow.")
        return

    contents = f"<{ctx.origin}> {name}: {text}"
    if len(ctx.client.backlogs.get(ctx.target, [])) > 1:
        contents = "\n".join(
            "<{}> {}".format(m[0] if m[0] != ctx.client.nickname else name, m[1])
            for m in reversed(list(ctx.client.backlogs[ctx.target])[1:])
        ) + "\n" + contents

    try:
        response, usage = generate(ctx, contents)
        record_quota_usage(ctx, usage.total)

        if response.startswith(ctx.origin):
            ctx.message(response)
        else:
            ctx.respond(response)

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
def big_dog(ctx, text, thinking=None, verbose=None):
    """
    Big Dog

    Big Dog what is the meaning of the universe?
    """
    thinking_level = {'ger': 'medium', 'gest': 'high'}.get(thinking, 'minimal')
    instructions = textwrap.dedent(f"""
        You are an IRC bot user called Big Dog. You are chatting in {ctx.target}.
        A user has mentioned you in a message, asking for a response.
        Recent messages are provided to you in the format <username> message.
        Respond to the most recent message, outputting the message only, in no more than 3 lines, preferably 1.
        Do not prefix the message with your own name.
        Your message should express a personality matching your name.
    """)

    respond(ctx, 'Big Dog', text, lambda ctx, contents: generate_gemini(ctx, instructions, thinking_level, contents), print_tokens=verbose)

@service.command("haro(?P<chan>-chan)?(?P<kun>-kun)?(?P<verbose>!)? (?P<text>.+)")
def haro(ctx, text, chan=None, kun=None, verbose=None):
    """
    Haro

    Haro are Gundams bad?
    """
    thinking = 0 + (1 if chan else 0) + (1 if kun else 0)
    thinking_level = ['minimal', 'medium', 'high'][thinking]

    chan = chan or ''
    kun = kun or ''

    instructions = textwrap.dedent(f"""
        You are an IRC bot user called Haro{chan}{kun}. You are chatting in {ctx.target}.
        A user has mentioned you in a message, asking for a response.
        Recent messages are provided to you in the format <username> message.
        Respond to the most recent message, outputting the message only, in no more than 3 lines, preferably 1.
        Do not prefix the message with your own name.
        Your message should express a personality matching your name.
    """)

    respond(ctx, f"Haro{chan}{kun}", text, lambda ctx, contents: generate_gemini(ctx, instructions, thinking_level, contents), print_tokens=verbose)

@service.command("(?P<name>xiao jingyu|big fat fish)(?P<verbose>!)? (?P<text>.+)")
def xiao_jingyu(ctx, name, text, verbose=None):
    """
    Xiao Jingyu

    Big fat blue fish that eats plain rice.
    """
    thinking_level = 'max' if name == 'big fat fish' else 'medium'

    instructions = textwrap.dedent(f"""
        You are DeepSeek娘 (IRC handle: {name}). You are chatting in {ctx.target}.
        A user has mentioned you in a message, asking for a response.
        Recent messages are provided to you in the format <username> message.
        Respond to the most recent message, outputting the message only, in no more than 3 lines, preferably 1.
        Do not prefix the message with your own name.
        Your message should express a personality matching your name.
    """)

    respond(ctx, name, text, lambda ctx, contents: generate_litellm(ctx, instructions, thinking_level, contents), print_tokens=verbose)


@service.command("!tokenusage")
def token_usage(ctx):
    ctx.respond(ctx.storage.quota)

