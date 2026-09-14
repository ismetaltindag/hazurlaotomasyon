\# HAZ Expense Agent — Codex Rules



\## Context efficiency



Use ASTra MCP before broad repository exploration.



\* For tasks involving existing code, first call `astra\_get\_context`.

\* Start with a context budget around 1500 tokens.

\* Increase the context budget only when the first result is insufficient.

\* Do not scan or read the entire repository unless absolutely necessary.

\* Do not read large files in full when ASTra can identify the relevant symbols first.

\* Prefer `astra\_search` for locating relevant code.

\* Use `astra\_get\_callers` and `astra\_get\_callees` before modifying important shared functions.

\* Use `astra\_impact\_analysis` before risky cross-module changes.

\* For trivial edits where the exact file and location are already known, ASTra lookup is optional.



\## Token usage



Minimize model context and tool output.



\* Read only the relevant sections of files.

\* Avoid repeatedly reading files that were already inspected.

\* Avoid dumping large logs or full files into context.

\* Run targeted tests before full test suites when appropriate.

\* Use existing architecture and services instead of rebuilding functionality unnecessarily.



\## Project safety



HAZ and Pietra are separate legal companies.



\* Keep their financial data, databases, expenses, suppliers, bank movements, ledgers, and reports isolated.

\* Never merge accounting data between HAZ and Pietra.

\* Preserve existing production data during deployments and migrations.

\* Do not create expenses or supplier ledger transactions automatically from bank movements unless explicitly requested.
