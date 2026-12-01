"""Fake `curl` for the bootstrap.sh tests (issue #67).

The tests install this file as `curl` first on PATH. It understands only the
curl options charts/lakekeeper-bootstrap/files/bootstrap.sh uses, and never
touches the network.

Each call is appended to $CURL_STUB_LOG as one JSON object per line:
    {"argv": [...], "stdin": "...", "method": "GET", "url": "http://..."}
stdin is read only when the call names it (`-K -` or `--data-binary @-`).

Answers come from the JSON file named in $CURL_STUB_ROUTES:
    {"HEAD http://s3.test/lakehouse": {"code": 200, "body": ""},
     "GET http://catalog.test/management/v1/warehouse": [
         {"code": 200, "body": {...}}, {"code": 200, "body": {...}}]}
A list is answered in order, one entry per call, and its last entry repeats.
A body that is not a string is written as JSON. The body goes to the `-o`
file and the code is printed for `-w '%{http_code}'`. A call without
`-w` (the reachability probe) just exits 0. A call with no route prints an
error to stderr and exits 99, so an unexpected request fails the test.
"""

import json
import os
import sys

# Options that take a value, so the URL is never mistaken for one.
WITH_VALUE = {
    "-K",
    "--config",
    "-X",
    "--request",
    "-H",
    "--header",
    "-o",
    "--output",
    "-w",
    "--write-out",
    "--aws-sigv4",
    "--data-binary",
    "--max-time",
}


def parse(argv):
    opts, positional = {}, []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in WITH_VALUE:
            opts[arg] = argv[i + 1]
            i += 2
            continue
        if arg.startswith("-"):
            opts[arg] = True
        else:
            positional.append(arg)
        i += 1
    return opts, positional


def main():
    argv = sys.argv[1:]
    opts, positional = parse(argv)
    if "--head" in opts:
        method = "HEAD"
    else:
        method = opts.get("-X", "POST" if "--data-binary" in opts else "GET")
    url = positional[-1] if positional else ""
    reads_stdin = opts.get("-K") == "-" or opts.get("--data-binary") == "@-"
    stdin = sys.stdin.read() if reads_stdin else None

    log = os.environ["CURL_STUB_LOG"]
    with open(log, "a") as fh:
        fh.write(
            json.dumps({"argv": argv, "stdin": stdin, "method": method, "url": url})
            + "\n"
        )

    if "-w" not in opts:
        return 0  # wait_for: any HTTP answer means reachable.

    with open(os.environ["CURL_STUB_ROUTES"]) as fh:
        routes = json.load(fh)
    key = f"{method} {url}"
    if key not in routes:
        print(f"curl stub: no route for {key}", file=sys.stderr)
        return 99
    answers = routes[key]
    if isinstance(answers, list):
        with open(log) as fh:
            seen = sum(
                1
                for line in fh
                if (c := json.loads(line))["method"] == method and c["url"] == url
            )
        answer = answers[min(seen, len(answers)) - 1]
    else:
        answer = answers
    body = answer.get("body", "")
    if not isinstance(body, str):
        body = json.dumps(body)
    with open(opts["-o"], "w") as fh:
        fh.write(body)
    sys.stdout.write(str(answer["code"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
