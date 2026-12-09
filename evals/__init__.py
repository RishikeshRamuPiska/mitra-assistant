"""
Evaluation of the Mitra assistant: whole conversations through the real prompt, model, agent loop,
executor gates and presenters, with pass/fail rules on every reply.

    datasets/      what we ask: scripted scenarios, and the catalogue picks that fill them in
    environment/   the world the agent acts in: the backend it calls (made up for anything personal)
    graders/       how a reply and a conversation are scored: plain functions, unit-tested
    runner.py      plays one scenario through agentic's run_turn and logs what happened
    __main__.py    the command line: `python -m evals run`

Not part of pytest: it calls the model. The Docker image carries it only for demo mode, which serves the backend
from environment/ (src/agentic/demo/backend.py). See evals/README.md.
"""
