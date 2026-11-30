import json
import os
import re
from typing import Type, TypeVar
from urllib.parse import urlparse

import ollama
from openai import OpenAI
from pydantic import BaseModel, ValidationError


T = TypeVar("T", bound=BaseModel)
SUPPORTED_PROVIDERS = {"ollama", "openrouter", "xai"}


class LocalLLMClient:
    """
    Shared structured-output client used by Specra's existing agents.

    LLM_PROVIDER selects the runtime:
      - ollama: local Ollama or an Ollama-compatible hosted endpoint
      - openrouter: OpenRouter's OpenAI-compatible API
      - xai: xAI's OpenAI-compatible API

    Ollama remains the default, preserving existing local installations.
    """

    def __init__(
        self,
        model_name: str = "qwen3:4b",
        num_predict: int = 3000,
        keep_alive: str = "30m",
        debug: bool = True,
    ):
        self.model_name = model_name
        self.num_predict = num_predict
        self.keep_alive = keep_alive
        self.debug = debug
        self.provider = os.getenv("LLM_PROVIDER", "ollama").strip().lower()

        if self.provider not in SUPPORTED_PROVIDERS:
            providers = ", ".join(sorted(SUPPORTED_PROVIDERS))
            raise ValueError(
                f"Unsupported LLM_PROVIDER '{self.provider}'. "
                f"Choose one of: {providers}."
            )

        self._ollama_client = None
        self._api_client = None
        self._is_ollama_cloud = False

        if self.provider == "ollama":
            host = os.getenv("OLLAMA_HOST", "").strip()
            api_key = os.getenv("OLLAMA_API_KEY", "").strip()
            host_name = (
                (urlparse(host).hostname or "").casefold()
                if host
                else ""
            )
            self._is_ollama_cloud = host_name in {
                "ollama.com",
                "www.ollama.com",
            }

            if host:
                headers = (
                    {"Authorization": f"Bearer {api_key}"}
                    if api_key
                    else {}
                )
                self._ollama_client = ollama.Client(
                    host=host,
                    headers=headers,
                )
            else:
                self._ollama_client = ollama.Client()
            return

        if self.provider == "openrouter":
            api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
            base_url = "https://openrouter.ai/api/v1"
            headers = {}
            site_url = os.getenv("OPENROUTER_SITE_URL", "").strip()
            app_name = os.getenv("OPENROUTER_APP_NAME", "Specra").strip()
            if site_url:
                headers["HTTP-Referer"] = site_url
            if app_name:
                headers["X-OpenRouter-Title"] = app_name
        else:
            api_key = os.getenv("XAI_API_KEY", "").strip()
            base_url = os.getenv(
                "XAI_BASE_URL",
                "https://api.x.ai/v1",
            ).strip()
            headers = {}

        if not api_key:
            variable = (
                "OPENROUTER_API_KEY"
                if self.provider == "openrouter"
                else "XAI_API_KEY"
            )
            raise ValueError(
                f"LLM_PROVIDER='{self.provider}' requires {variable} "
                "to be configured in the backend environment."
            )

        self._api_client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            default_headers=headers or None,
            timeout=180.0,
        )

    def generate_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        output_schema: Type[T],
    ) -> T:
        if not system_prompt.strip():
            raise ValueError("System prompt cannot be empty.")
        if not user_prompt.strip():
            raise ValueError("User prompt cannot be empty.")

        schema = output_schema.model_json_schema()
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        if self.provider == "ollama":
            request_options = {}
            if self._is_ollama_cloud:
                # Ollama Cloud currently does not support the format/schema
                # argument. Put the schema in the prompt and validate locally.
                schema_text = json.dumps(
                    schema,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                messages[0]["content"] += (
                    "\n\nSTRICT OUTPUT CONTRACT:\n"
                    "Return exactly one JSON object matching the JSON Schema "
                    "provided in the user's message. Do not return Markdown, "
                    "code fences, reasoning, or commentary. Include every "
                    "required field using the correct JSON types. Do not add "
                    "fields that are not allowed by the schema."
                )
                messages[1]["content"] += (
                    "\n\nOUTPUT JSON SCHEMA (follow this schema exactly):\n"
                    f"{schema_text}\n"
                    "Return only the JSON object, with no surrounding text."
                )
            else:
                # Preserve native constrained structured output for local Ollama.
                request_options["format"] = schema

            response = self._ollama_client.chat(
                model=self.model_name,
                messages=messages,
                think=False,
                stream=False,
                keep_alive=self.keep_alive,
                options={
                    "temperature": 0,
                    "num_predict": self.num_predict,
                },
                **request_options,
            )
            content = response.message.content
            if not content:
                raise RuntimeError("LLM returned an empty response.")

            if self.debug:
                self._print_ollama_metrics(
                    response=response,
                    system_prompt=messages[0]["content"],
                    user_prompt=messages[1]["content"],
                    output=content,
                )
        else:
            # JSON mode is broadly supported by compatible remote providers.
            # Put the complete Pydantic schema in the prompt and always validate
            # the returned object locally before any agent sees it.
            schema_text = json.dumps(
                schema,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            messages[0]["content"] += (
                "\n\nSTRICT OUTPUT CONTRACT:\n"
                "Return exactly one JSON object matching the JSON Schema "
                "provided in the user's message. Include all required fields "
                "with correct JSON types. Do not return Markdown, code fences, "
                "reasoning, or commentary."
            )
            messages[1]["content"] += (
                "\n\nOUTPUT JSON SCHEMA (follow this schema exactly):\n"
                f"{schema_text}\n"
                "Return only the JSON object, with no surrounding text."
            )
            response = self._create_remote_completion(messages)
            content = response.choices[0].message.content
            if not content:
                raise RuntimeError(
                    f"{self.provider} returned an empty response."
                )
            if self.debug:
                self._print_remote_metrics(
                    response=response,
                    system_prompt=messages[0]["content"],
                    user_prompt=messages[1]["content"],
                    output=content,
                )

        return self._validate_output(content, output_schema)

    def _create_remote_completion(self, messages):
        """Call hosted providers and recover from provider-reported token-budget limits.

        OpenRouter can reject a request when max_tokens is larger than the
        account's currently affordable output budget, even when the prompt
        itself is valid. Retry only that specific condition with a safe margin;
        never retry authentication, rate-limit, or unrelated provider errors.
        """
        requested_tokens = max(256, int(self.num_predict))
        attempts = 0

        while True:
            try:
                return self._api_client.chat.completions.create(
                    model=self.model_name,
                    messages=messages,
                    temperature=0,
                    max_tokens=requested_tokens,
                    response_format={"type": "json_object"},
                )
            except Exception as exc:
                message = str(exc)
                affordable = re.search(
                    r"can only afford\\s+(\\d+)",
                    message,
                    flags=re.IGNORECASE,
                )
                is_budget_error = (
                    affordable is not None
                    and (
                        "more credits" in message.casefold()
                        or "max_tokens" in message.casefold()
                    )
                )
                if not is_budget_error or attempts >= 2:
                    raise

                available_tokens = int(affordable.group(1))
                # Leave room for provider-side accounting differences.
                reduced_limit = min(requested_tokens - 1, available_tokens - 128)
                if reduced_limit < 256:
                    raise

                requested_tokens = reduced_limit
                attempts += 1

    @staticmethod
    def _validate_output(content: str, output_schema: Type[T]) -> T:
        try:
            return output_schema.model_validate_json(content)
        except Exception as exc:
            direct_error = exc

        # Hosted models can add a preamble or Markdown fences. Extract JSON
        # candidates, but accept only one that passes the original schema.
        decoder = json.JSONDecoder()
        validation_errors = []

        for match in re.finditer(r"\{", content):
            try:
                candidate, _ = decoder.raw_decode(content[match.start():])
            except json.JSONDecodeError:
                continue

            if not isinstance(candidate, dict):
                continue

            try:
                return output_schema.model_validate(candidate)
            except ValidationError as exc:
                validation_errors.append(exc)

        if validation_errors:
            latest = validation_errors[-1]
            details = "; ".join(
                f"{'.'.join(str(part) for part in item['loc']) or '<root>'}: "
                f"{item['msg']}"
                for item in latest.errors()[:8]
            )
        else:
            details = (
                "response was not valid JSON matching the expected object"
            )

        raise RuntimeError(
            f"LLM output failed the {output_schema.__name__} schema: {details}"
        ) from direct_error

    def _print_ollama_metrics(
        self,
        response,
        system_prompt: str,
        user_prompt: str,
        output: str,
    ) -> None:
        prompt_chars = len(system_prompt) + len(user_prompt)
        output_chars = len(output)
        prompt_eval_count = getattr(response, "prompt_eval_count", None)
        eval_count = getattr(response, "eval_count", None)
        prompt_eval_duration = getattr(response, "prompt_eval_duration", None)
        eval_duration = getattr(response, "eval_duration", None)
        total_duration = getattr(response, "total_duration", None)

        def seconds(value):
            return None if value is None else value / 1_000_000_000

        prompt_seconds = seconds(prompt_eval_duration)
        generation_seconds = seconds(eval_duration)
        total_seconds = seconds(total_duration)
        generation_tps = None

        if eval_count and generation_seconds and generation_seconds > 0:
            generation_tps = eval_count / generation_seconds

        print("\n[LLM Diagnostics]")
        print(f"Provider: {self.provider}")
        print(f"Model: {self.model_name}")
        print(f"Prompt characters: {prompt_chars}")
        print(f"Output characters: {output_chars}")

        if prompt_eval_count is not None:
            print(f"Prompt tokens: {prompt_eval_count}")
        if eval_count is not None:
            print(f"Output tokens: {eval_count}")
        if prompt_seconds is not None:
            print(f"Prompt evaluation: {prompt_seconds:.2f}s")
        if generation_seconds is not None:
            print(f"Generation: {generation_seconds:.2f}s")
        if total_seconds is not None:
            print(f"Total Ollama time: {total_seconds:.2f}s")
        if generation_tps is not None:
            print(f"Generation speed: {generation_tps:.2f} tokens/sec")
        print()

    def _print_remote_metrics(
        self,
        response,
        system_prompt: str,
        user_prompt: str,
        output: str,
    ) -> None:
        usage = getattr(response, "usage", None)
        print("\n[LLM Diagnostics]")
        print(f"Provider: {self.provider}")
        print(f"Model requested: {self.model_name}")
        print(
            "Prompt characters: "
            f"{len(system_prompt) + len(user_prompt)}"
        )
        print(f"Output characters: {len(output)}")
        if usage is not None:
            if getattr(usage, "prompt_tokens", None) is not None:
                print(f"Prompt tokens: {usage.prompt_tokens}")
            if getattr(usage, "completion_tokens", None) is not None:
                print(f"Output tokens: {usage.completion_tokens}")
            if getattr(usage, "total_tokens", None) is not None:
                print(f"Total tokens: {usage.total_tokens}")
        print()
