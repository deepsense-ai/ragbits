"""
Ragbits Core Example: Local LLM with Rapid-MLX via LiteLLM

This example demonstrates how to use LiteLLM to connect to a model served locally by Rapid-MLX
(an OpenAI-compatible inference server for Apple Silicon Macs).
Before running, install Rapid-MLX (requires Python 3.12+) and start the server in a separate terminal:

    ```bash
    pip install rapid-mlx
    rapid-mlx serve qwen3.5-4b-4bit --port 8000
    ```

To run the script, execute the following command:

    ```bash
    uv run examples/core/llms/rapid_mlx.py
    ```
"""

# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "ragbits-core",
# ]
# ///

import asyncio

from ragbits.core.llms import LiteLLM

RAPID_MLX_API_BASE = "http://localhost:8000/v1"
RAPID_MLX_MODEL = "openai/qwen3.5-4b-4bit"


async def main() -> None:
    """
    Run the example.
    """
    # Rapid-MLX does not check the API key by default, but LiteLLM's OpenAI client requires one.
    llm = LiteLLM(model_name=RAPID_MLX_MODEL, api_base=RAPID_MLX_API_BASE, api_key="not-needed")
    response = await llm.generate("What is the capital of Poland?")
    print(response)


if __name__ == "__main__":
    asyncio.run(main())
