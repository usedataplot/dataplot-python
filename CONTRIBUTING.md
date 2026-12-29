# Contributing

Thank you for helping. Bug reports, questions and pull requests are all welcome.

## Before you start

For anything larger than a small fix, [open an issue](https://github.com/usedataplot/dataplot-python/issues) first,
so nobody works on something that cannot be merged.

DataPlot is developed in a private repository, and each release is copied here as one commit. So a pull
request is not merged with the button: we bring your change over, credit you in the commit, and it
appears here with the next release. We tell you in the pull request when that happens.

## Work on it

You need Python 3.9 or later.

```sh
pip install . ruff mypy
ruff check && ruff format --check    # `ruff format` formats the code
mypy --strict src
python -m unittest discover tests
```

| Where |  |
|---|---|
| `_client.py` | What people call: the client and `person` |
| `_event.py` | What an event may hold, and copying it |
| `_sender.py` | Sending, and what to do when that fails |
| `example/app.py` | A small server to try a change in |

## What we look for

- **It never breaks the app that uses it.** Public methods do not throw, and nothing waits on the
  network.
- **It collects nothing by surprise.** It sends what it is given, and nothing about the server.
- **All SDKs behave the same.** The cases in [`tests/protocol`](tests/protocol) run against
  every SDK, in every language, and against the server.
- **No dependencies.**
- **Plain words.** Names and comments say what something is for. A comment explains why, not what.
- **A test** for every change in behavior.
