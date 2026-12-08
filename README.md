# ReconcileAI

ReconcileAI compares invoices with settled payments and linked refunds. It calculates balances, flags exceptions, and retrieves financial policy passages. The local agent writes explanations and recommends review steps using the receipt and those passages. Recommendations carry supporting policy citations. The browser supports CSV uploads, follow-up questions, downloadable JSON reports, and Faithfulness and Recall scores for the explanation.

## Project structure

| Path | Contents |
| --- | --- |
| `reconcile_ai/reconciliation/` | Input validation and exact reconciliation calculations |
| `reconcile_ai/agents/` | IAT agent, tools, and case sessions |
| `reconcile_ai/reviews/` | Findings, generated recommendations, and follow-up answers |
| `reconcile_ai/policy/` | Policy catalog, indexing, and retrieval |
| `reconcile_ai/evaluation/` | IAT tool checks and explanation scoring |
| `reconcile_ai/api/` | Local API, saved reviews, and scoring jobs |
| `frontend/` | Browser interface and blank CSV templates |
| `policies/` | Versioned policy sources, reviewed sections, and the corpus manifest |
| `config/` | Agent and policy-ingestion settings |
| `scripts/` | PowerShell setup and startup scripts |
| `tests/` | Self-contained offline checks |

## Set up on Windows

Open PowerShell in the extracted `ReconcileAI` folder. Setup requires `uv`, access to the approved Oracle IAT package registry, and a local Oracle Database with vector support. Start Ollama and make these models available:

| Model | Role |
| --- | --- |
| `llama3.2:latest` | Review explanations and follow-up answers |
| `qwen3:1.7b` | Tool coordination and explanation evaluation |
| `qwen3-embedding:0.6b` | Policy retrieval |

Run the service setup once. It creates the Python 3.12 environment and generates the local workspace key.

```powershell
.\scripts\Setup-IatService.ps1
```

Ask the local Oracle administrator to provision a `RECONCILEAI` user in `FREEPDB1` with `CREATE SESSION`, `CREATE TABLE`, and quota on its tablespace. Create a private `.env` in the project folder with the following settings. Replace the password placeholder with the schema password.

```dotenv
RECONCILE_DB_USER=RECONCILEAI
RECONCILE_DB_PASSWORD=<your-schema-password>
RECONCILE_DB_DSN=127.0.0.1:1521/FREEPDB1
```

Initialize the policy table and ingest the reviewed rules.

```powershell
.\.venv\Scripts\python.exe -m reconcile_ai.policies --setup-table
.\.venv\Scripts\python.exe -m reconcile_ai.policies --ingest
.\.venv\Scripts\python.exe -m reconcile_ai.policies --verify
```

For explanation scoring, run the one-time evaluator setup. It creates a separate Python 3.13 environment.

```powershell
.\scripts\Setup-IatResponseEvaluation.ps1
```

## Use the browser workspace

Start the service and open the local workspace. Browser access is automatic on the same computer. [Open ReconcileAI](http://127.0.0.1:8014/ui/)

```powershell
.\scripts\Start-IatService.ps1
```

1. Download the blank CSV templates from the upload cards and fill them with your own records.
2. Upload an invoice CSV and a payment CSV. Add a refund CSV if you have settled refunds linked to supplied payments. Use `YYYY-MM-DD` dates and decimal amounts without currency symbols.
3. Select the date to reconcile through and click **Reconcile records**.
4. Check the balances and the agent's review order under **Suggested next steps**. The agent chooses Oracle search topics, writes a question for each, selects relevant policy sections, and writes its observations and recommendations from the receipt. Findings it leaves out are displayed as unranked. Use **Ask Ollama** for a follow-up. The agent selects records from the current review and policy passages from the approved catalog, then cites the sources used in its answer.
5. Click **Score explanation** to see **Faithfulness** (evidence support for facts and suggestions) and **Recall** (coverage of the calculated findings). Use **Download report** to save the result.

The included policy corpus consists of synthetic assignment rules. Its configured scope covers INR and snapshots from 2026-11-01. Reviews suggest actions for finance staff. They do not execute payments, refunds, or ledger updates.

The downloaded JSON lists the selected Oracle search topics and questions under `result.policy_evidence.search_questions`. Keys are in `currency/topic` format. Oracle applies the existing approval and scope filters to each search.

If the agent returns no usable search for a currency that has eligible policies, the service searches Oracle once using the receipt's observed findings. The report labels that query `SCOPED_RECEIPT_FALLBACK`. A currency without eligible policies still reports insufficient evidence.

The agent chooses which review tools to call. Receipt lookups and policy searches require a receipt created in the same session. If the agent ends a full review after calculating the receipt but before searching policies, the service attempts that missing lookup once. The downloaded JSON shows the calls in `result.tool_events` and labels a recovery call with `invoked_by: completion_recovery`.

## Offline commands

Supply your own JSON snapshot to run the calculation engine directly.

```powershell
python -m reconcile_ai --input "C:\path\to\snapshot.json" --review-report --output reports\review.json
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

With the evaluator set up, you can also score a downloaded review against its original input snapshot.

```powershell
.\.venv-response-evaluation\Scripts\python.exe -m reconcile_ai.evaluate_response --report "C:\path\to\review.json" --snapshot "C:\path\to\snapshot.json" --receipt-reference --output reports\scores.json
```
