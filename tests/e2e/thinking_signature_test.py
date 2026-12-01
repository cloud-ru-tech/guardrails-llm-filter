#!/usr/bin/env python3
"""Regression for issue #56: Anthropic thinking-block event order.

When a request triggers at least one masking rule, the demasker holds a
pending tail (maxPending > 0). That tail must be flushed as thinking_delta
BEFORE signature_delta — signature must remain the last delta of the block.

Upstream (X-Echo-Mode: thinking) emits a correct stream:
  thinking_delta* → signature_delta → content_block_stop → tool_use...

We POST once with maskable content (rule triggered) and once without, and
assert signature_delta is the last content_block_delta for index 0 in both
cases. Also reassemble thinking text and tool_use JSON for demask sanity.
"""
import json, os, re, subprocess, sys

GW = os.environ.get("GW", "http://localhost:8080")
PATH = "/v1/messages"
PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_\d+>")
EMAIL = "thinker@example.com"
PLAIN = "no sensitive content here"

results = []


def check(name, ok, note=""):
    results.append((name, ok, note))
    print(f"  {'PASS' if ok else 'FAIL'} {name}" + (f"  {note}" if note and not ok else ""))


def send(text, tid, chunk=5):
    body = {
        "model": "demo",
        "stream": True,
        "max_tokens": 256,
        "messages": [{"role": "user", "content": text}],
    }
    cmd = [
        "curl", "-sS", "-N", "-m", "30", "-D", "-", f"{GW}{PATH}",
        "-H", "Content-Type: application/json", "-H", "Expect:",
        "-H", "X-Echo-Mode: thinking",
        "-H", f"X-Test-Id: {tid}",
        "-H", f"X-Chunk-Runes: {chunk}",
        "--data-binary", "@-",
    ]
    p = subprocess.run(
        cmd,
        input=json.dumps(body, ensure_ascii=False).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    raw = p.stdout
    while raw[:5] == b"HTTP/" and b"\r\n\r\n" in raw and b" 1" in raw.split(b"\r\n", 1)[0][:12]:
        raw = raw.split(b"\r\n\r\n", 1)[1]
    hdr, _, bod = raw.partition(b"\r\n\r\n")
    status = "?"
    for line in hdr.split(b"\r\n"):
        if line.startswith(b"HTTP/"):
            status = line.split(b" ")[1].decode()
    return status, bod.decode("utf-8", "replace")


def parse_sse(text):
    events = []
    for fr in re.split(r"\n\n", text):
        data = None
        for line in fr.splitlines():
            if line.startswith("data:"):
                data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            events.append(json.loads(data))
        except Exception:
            return None, f"bad_sse_frame:{data[:80]!r}"
    return events, None


def assert_signature_terminal(events):
    """Return (ok, note, thinking_text, tool_json)."""
    deltas0 = []
    thinking_parts = []
    tool_parts = []
    for ev in events:
        if ev.get("type") != "content_block_delta":
            continue
        idx = ev.get("index")
        d = ev.get("delta") or {}
        dt = d.get("type")
        if idx == 0:
            deltas0.append(dt)
            if dt == "thinking_delta":
                thinking_parts.append(d.get("thinking") or "")
        elif idx == 1 and dt == "input_json_delta":
            tool_parts.append(d.get("partial_json") or "")

    if not deltas0:
        return False, "no index=0 deltas", "", ""
    if deltas0[-1] != "signature_delta":
        return False, f"last index=0 delta is {deltas0[-1]!r}, order={deltas0}", "".join(thinking_parts), "".join(tool_parts)
    if "signature_delta" not in deltas0:
        return False, "missing signature_delta", "".join(thinking_parts), "".join(tool_parts)
    # No thinking_delta after the (last) signature.
    last_sig = max(i for i, t in enumerate(deltas0) if t == "signature_delta")
    if any(t == "thinking_delta" for t in deltas0[last_sig + 1 :]):
        return False, f"thinking_delta after signature: {deltas0}", "".join(thinking_parts), "".join(tool_parts)
    return True, f"order_ok deltas={len(deltas0)}", "".join(thinking_parts), "".join(tool_parts)


print("A. Thinking + signature with rule triggered (maskable request body)")
status, body = send(EMAIL, "thinking.triggered", chunk=5)
events, err = (parse_sse(body) if status == "200" else (None, f"http_{status}"))
if err:
    check("triggered: parse SSE", False, err)
else:
    ok, note, thinking, tool_json = assert_signature_terminal(events)
    check("triggered: signature_delta is terminal for thinking block", ok, note)
    leaked = bool(PLACEHOLDER_RE.search(thinking or ""))
    check("triggered: thinking demasked (no placeholder leak)", not leaked and EMAIL in thinking,
          f"thinking={thinking!r} leaked={leaked}")
    tool_ok = False
    tool_note = ""
    try:
        tool_obj = json.loads(tool_json)
        tool_ok = tool_obj.get("q") == EMAIL and not PLACEHOLDER_RE.search(tool_json)
        tool_note = f"q={tool_obj.get('q')!r}"
    except Exception as e:
        tool_note = f"invalid tool json: {e}; raw={tool_json!r}"
    check("triggered: tool_use partial_json reassembles to original", tool_ok, tool_note)

print("B. Thinking + signature with no rule triggered (passthrough demask)")
status, body = send(PLAIN, "thinking.passthrough", chunk=5)
events, err = (parse_sse(body) if status == "200" else (None, f"http_{status}"))
if err:
    check("passthrough: parse SSE", False, err)
else:
    ok, note, thinking, tool_json = assert_signature_terminal(events)
    check("passthrough: signature_delta is terminal for thinking block", ok, note)
    check("passthrough: thinking text echoed", thinking == PLAIN, f"thinking={thinking!r}")

npass = sum(1 for _, ok, _ in results if ok)
print(f"\nTHINKING/SIGNATURE TESTS: {npass}/{len(results)} passed")
sys.exit(0 if npass == len(results) else 1)
