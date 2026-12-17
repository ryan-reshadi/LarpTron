"""Measure fresh hosted completions through the HUD. Read public questions on stdin.

The transport gate checks provenance, citations and latency. Review the returned
claims against the linked pages separately before drawing accuracy conclusions.
"""

import json
import sys
from urllib.parse import urlsplit

import httpx

if __package__:
    from .benchmark_factual_questions import isolated_api, submit
else:
    from benchmark_factual_questions import isolated_api, submit


def remote_completion(reply, elapsed, audit):
    sources = reply.get("sources") or []
    return bool(
        elapsed < 10
        and audit.get("cache_hit") is False
        and audit.get("route") == "research"
        and audit.get("agent_model")
        and audit.get("agent_outcome") == "verified"
        and audit.get("outcome") == "answered"
        and reply.get("content")
        and sources
        and all(
            urlsplit(s.get("url", "")).scheme in {"https", "http"}
            and urlsplit(s["url"]).hostname
            for s in sources
        )
    )


def main():
    questions = [line.strip() for line in sys.stdin if line.strip()]
    if not questions or len({" ".join(q.casefold().split()) for q in questions}) != len(
        questions
    ):
        raise SystemExit("Provide unique public questions, one per line.")
    passed = 0
    with isolated_api() as base, httpx.Client(timeout=30) as client:
        for question in questions:
            reply, elapsed, audit = submit(client, base, question, False)
            ok = remote_completion(reply, elapsed, audit)
            passed += int(ok)
            print(
                json.dumps(
                    {
                        "question": question,
                        "seconds": round(elapsed, 3),
                        "remote_completion": ok,
                        "answer": reply.get("content"),
                        "sources": reply.get("sources"),
                        "audit": audit,
                    }
                ),
                flush=True,
            )
            if audit.get("agent_outcome") in {"rate_limited", "no_eligible_model"}:
                break
    print(json.dumps({"remote_completions": passed, "requested": len(questions)}))
    return int(passed != len(questions))


if __name__ == "__main__":
    raise SystemExit(main())
