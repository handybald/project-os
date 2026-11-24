# RISK-001: Provider CLI drift

Agent CLIs change flags and output formats frequently. Mitigation: capability reporting,
fake-CLI tests, `pos providers smoke`, adapters isolated in `adapters/providers.py`.
Likelihood: high · Impact: medium.
