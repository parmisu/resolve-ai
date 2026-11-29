"""Command-line entry point for indexing knowledge embeddings."""

import argparse
import json
import sys
from dataclasses import asdict

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine
from app.retrieval.embeddings import EmbeddingError, OllamaEmbedder
from app.retrieval.vector_index import index_active_chunks


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate and persist embeddings for active chunks."
    )
    parser.add_argument(
        "--ollama-url",
        default="http://127.0.0.1:11434",
        help="Ollama server URL.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=8,
        help="Number of chunks per embedding request, from 1 to 64.",
    )
    args = parser.parse_args()

    try:
        with httpx.Client(
            base_url=args.ollama_url,
            timeout=120.0,
            trust_env=False,
        ) as client:
            embedder = OllamaEmbedder(client)
            result = index_active_chunks(
                engine,
                embedder,
                batch_size=args.batch_size,
            )
    except (EmbeddingError, ValueError) as exc:
        print(f"Embedding indexing failed: {exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print(
            "Embedding indexing failed: database operation failed.",
            file=sys.stderr,
        )
        return 1
    finally:
        engine.dispose()

    print(json.dumps(asdict(result), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
