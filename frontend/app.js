import { parseDataset } from './imports.js';

const $ = id => document.getElementById(id);
const kinds = ['invoices', 'payments', 'refunds'];
const records = { invoices: null, payments: null, refunds: [] };
const fileVersions = { invoices: 0, payments: 0, refunds: 0 };
const importing = new Set(), importErrors = new Set();
const MAX_FILE_BYTES = 3 * 1024 * 1024;
const activeRequests = new Set();
let generation = 0, busy = false, job = null, report = null;

function node(tag, content, className) {
  const element = document.createElement(tag);
  if (content !== undefined && content !== null) element.textContent = String(content);
  if (className) element.className = className;
  return element;
}
function friendly(value) { return String(value ?? '').toLowerCase().replaceAll('_', ' ').replace(/^./, c => c.toUpperCase()); }
function amount(value) {
  if (typeof value !== 'string' || !/^-?\d+(\.\d+)?$/.test(value)) return '—';
  const [whole, fraction] = value.split('.');
  return whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',') + (fraction === undefined ? '' : '.' + fraction);
}
function notice(message, info = false) {
  $('notice').textContent = message;
  $('notice').className = info ? 'notice info' : 'notice';
  $('notice').hidden = !message;
}
function setBusy(value) {
  busy = value;
  for (const id of ['reconcile', 'resume', 'retry', 'as-of-date']) $(id).disabled = value || importing.size > 0;
  for (const kind of kinds) {
    $('file-' + kind).disabled = value || importing.has(kind);
    document.querySelector('.remove-file[data-kind="' + kind + '"]').disabled = value || (!importErrors.has(kind) && !importing.has(kind) && (records[kind] === null || (kind === 'refunds' && !records[kind].length)));
  }
  $('reconcile').textContent = value ? 'Preparing review…' : 'Reconcile records';
}
function showProgress(title, message, id = '') {
  $('progress').hidden = false;
  $('progress-title').textContent = title;
  $('progress-message').textContent = message;
  $('progress-id').textContent = id;
}
function clearResults() {
  report = null;
  $('result-content').hidden = true;
  $('results').hidden = true;
  $('citations').hidden = true;
  $('download').hidden = true;
  for (const id of ['totals', 'invoice-table', 'payment-table', 'refund-table', 'issues', 'explanation', 'review-findings']) $(id).replaceChildren();
  $('review-plan').hidden = true;
  $('result-status').textContent = '';
  $('result-meta').textContent = '';
  $('citation-count').textContent = '';
  $('citation-content').replaceChildren();
  $('evaluation-panel').hidden = true;
  $('evaluation-scores').replaceChildren();
  $('evaluation-status').textContent = '';
  $('evaluation-claims').hidden = true;
  $('claim-list').replaceChildren();
  $('question-panel').hidden = true;
  $('review-question').value = '';
  $('ask-question').disabled = false;
  $('question-status').textContent = '';
  $('question-answers').replaceChildren();
}
function invalidateJob() {
  generation += 1;
  for (const request of activeRequests) request.abort();
  activeRequests.clear();
  job = null;
  $('progress').hidden = true;
  $('retry').hidden = true;
  setBusy(false);
}
function refreshPreview() {
  const loaded = kinds.filter(kind => records[kind] !== null);
  $('preview').hidden = !loaded.length;
  $('preview-count').textContent = '(' + loaded.reduce((total, kind) => total + records[kind].length, 0) + ' rows)';
  const content = $('preview-content');
  content.replaceChildren();
  for (const kind of loaded) {
    content.append(node('p', friendly(kind) + ' · ' + records[kind].length + ' rows', 'preview-caption'));
    if (records[kind].length) {
      const headers = Object.keys(records[kind][0]);
      content.append(table(headers.map(key => ({ label: friendly(key), key })), records[kind].slice(0, 5)));
      if (records[kind].length > 5) content.append(node('p', 'Showing the first 5 rows. All imported rows are submitted.', 'preview-note'));
    } else content.append(node('p', 'No records in this file.', 'preview-note'));
  }
}
function updateFile(kind, data, label) {
  records[kind] = data;
  $('state-' + kind).textContent = label;
  $('card-' + kind).classList.toggle('loaded', data !== null && (kind !== 'refunds' || data.length > 0));
  document.querySelector('.remove-file[data-kind="' + kind + '"]').disabled = data === null || (kind === 'refunds' && !data.length);
  refreshPreview();
}
for (const kind of kinds) {
  $('file-' + kind).addEventListener('change', async event => {
    if (busy) return;
    invalidateJob();
    clearResults();
    notice('');
    const version = ++fileVersions[kind];
    importErrors.delete(kind);
    const file = event.target.files[0];
    updateFile(kind, kind === 'refunds' ? [] : null, kind === 'refunds' ? 'No refunds added' : 'No file selected');
    if (!file) return;
    importing.add(kind); setBusy(false);
    try {
      if (!/\.csv$/i.test(file.name)) throw new Error('Choose a .csv file. PDF and spreadsheet workbooks are not supported in this step.');
      if (file.size > MAX_FILE_BYTES) throw new Error('This file exceeds 3 MB. Split the records into a smaller snapshot.');
      let text;
      try {
        text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
      } catch {
        throw new Error('This CSV could not be read as UTF-8. Save it as UTF-8 CSV and try again.');
      }
      if (fileVersions[kind] !== version) return;
      const data = parseDataset(text, kind);
      updateFile(kind, data, file.name + ' · ' + data.length + ' rows');
    } catch (error) {
      if (fileVersions[kind] !== version) return;
      importErrors.add(kind);
      $('state-' + kind).textContent = 'Import failed · replace or clear this file';
      notice(friendly(kind) + ': ' + error.message);
      event.target.value = '';
    } finally { if (fileVersions[kind] === version) { importing.delete(kind); setBusy(busy); } }
  });
}
for (const button of document.querySelectorAll('.remove-file')) {
  button.addEventListener('click', () => {
    const kind = button.dataset.kind;
    ++fileVersions[kind];
    importing.delete(kind); importErrors.delete(kind);
    invalidateJob(); clearResults(); notice('');
    $('file-' + kind).value = '';
    updateFile(kind, kind === 'refunds' ? [] : null, kind === 'refunds' ? 'No refunds added' : 'No file selected');
  });
}
$('as-of-date').addEventListener('change', () => { invalidateJob(); clearResults(); notice(''); });
class ApiError extends Error {
  constructor(status, code, requestId) {
    const questionErrors = {
      QUESTION_CONTEXT_TOO_LARGE: 'This review is large. Try asking about a specific invoice, payment, or refund ID.',
      FOLLOW_UP_UNAVAILABLE: 'The local model could not answer. Check that Ollama is running with llama3.2:latest and try again.',
    };
    const messages = {
      401: 'Open ReconcileAI directly from the local service in your browser, then retry.',
      404: 'This review was not found. Check the execution ID.',
      409: 'This request conflicts with an existing review. Start a new review with the intended records.',
      413: 'The combined records are too large for this service. Use a smaller snapshot.',
      422: 'The records could not be accepted. Check dates, currencies, duplicate IDs and refund links. Payments and refunds must be SETTLED; dates must fit the reconciliation date.',
      503: 'The service is busy or storage is temporarily unavailable. Retry this request shortly.'
    };
    super((questionErrors[code] ?? messages[status] ?? 'The service could not complete this request. Retry shortly.') + (requestId && /^req-[a-f0-9]{32}$/.test(requestId) ? ' Reference: ' + requestId : ''));
    this.status = status; this.code = code;
  }
}
async function api(path, options = {}, timeout = 20000) {
  const controller = new AbortController();
  activeRequests.add(controller);
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(path, { ...options, mode: 'same-origin', credentials: 'omit',
      headers: { 'Content-Type': 'application/json', 'X-Reconcile-Workspace': 'local' },
      cache: 'no-store', signal: controller.signal });
    let body;
    try { body = await response.json(); } catch { throw new Error('An incomplete service response was received. Retry to check the same run.'); }
    if (!response.ok) throw new ApiError(response.status, body.error_code, body.request_id);
    return body;
  } catch (error) {
    if (error instanceof ApiError || (error instanceof Error && error.message.startsWith('An incomplete'))) throw error;
    throw new Error('Connection interrupted. The run may still be processing. Retry to check its status without starting it again.');
  } finally {
    clearTimeout(timer);
    activeRequests.delete(controller);
  }
}
function validateSnapshot() {
  if (importing.size) throw new Error('Wait for the selected CSV files to finish importing.');
  if (importErrors.size) throw new Error('Replace or clear the files that failed to import before reconciling.');
  if (records.invoices === null || records.payments === null) throw new Error('Add both an invoice CSV and a payment CSV. A header-only CSV is valid when there are no records.');
  const asOf = $('as-of-date').value;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(asOf)) throw new Error('Choose the date to reconcile through.');
  for (const invoice of records.invoices) {
    if (invoice.issued_on > asOf) throw new Error('An invoice was issued after the reconciliation date. Check ' + invoice.invoice_id + '.');
    if (invoice.due_on < invoice.issued_on) throw new Error('An invoice is due before its issue date. Check ' + invoice.invoice_id + '.');
  }
  for (const kind of ['payments', 'refunds']) {
    const field = kind === 'payments' ? 'paid_on' : 'refunded_on';
    if (records[kind].some(record => record[field] > asOf)) throw new Error(friendly(kind) + ' include a date after the reconciliation date.');
  }
  const snapshot = structuredClone({ as_of_date: asOf, ...records });
  if (new TextEncoder().encode(JSON.stringify({ snapshot })).length > 10 * 1024 * 1024) throw new Error('The combined snapshot exceeds the service limit. Use fewer records.');
  return snapshot;
}
$('reconcile-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (busy) return;
  try {
    if (job && !job.terminal) { await continueJob(); return; }
    const snapshot = validateSnapshot();
    invalidateJob(); clearResults(); notice('');
    job = { snapshot, caseId: null, executionId: null, idempotencyKey: crypto.randomUUID() };
    await continueJob();
  } catch (error) { notice(error.message); }
});
$('retry').addEventListener('click', () => { if (!busy && job) continueJob(); });
$('resume').addEventListener('click', () => {
  if (busy) return;
  try {
    const id = $('execution-id').value.trim();
    if (!/^exec-[0-9a-f]{32}$/.test(id)) throw new Error('Enter a complete execution ID beginning with exec-.');
    invalidateJob(); clearResults(); notice('');
    job = { executionId: id };
    continueJob();
  } catch (error) { notice(error.message); }
});
async function continueJob() {
  const current = generation, currentJob = job;
  if (!currentJob || busy) return;
  setBusy(true); notice(''); $('retry').hidden = true;
  try {
    if (!currentJob.caseId && !currentJob.executionId) {
      showProgress('Saving your records', 'Checking the imported files.');
      const created = await api('/api/cases', { method: 'POST', body: JSON.stringify({ snapshot: currentJob.snapshot }) });
      if (current !== generation) return;
      currentJob.caseId = created.case_id;
    }
    if (!currentJob.executionId) {
      showProgress('Starting reconciliation', 'Preparing your review.');
      const started = await api('/api/cases/' + currentJob.caseId + '/runs', { method: 'POST', body: JSON.stringify({ idempotency_key: currentJob.idempotencyKey }) });
      if (current !== generation) return;
      currentJob.executionId = started.execution_id;
      if (started.status !== 'PENDING') { finish(started); return; }
    }
    $('execution-id').value = currentJob.executionId;
    showProgress('Reconciling and gathering policy evidence', 'The assistant is checking the calculation and retrieving applicable demo policy sections. This can take a few minutes. Keep this execution ID to reopen the review.', currentJob.executionId);
    const deadline = Date.now() + 600000;
    while (current === generation && Date.now() < deadline) {
      const response = await api('/api/runs/' + currentJob.executionId);
      if (current !== generation) return;
      if (response.status !== 'PENDING') { finish(response); return; }
      await new Promise(resolve => setTimeout(resolve, 2000));
    }
    if (current === generation) throw new Error('This review is still pending. Retry to check the same run; no second run will be started.');
  } catch (error) {
    if (current !== generation) return;
    $('progress').hidden = true;
    notice(error.message);
    $('retry').hidden = error instanceof ApiError && [401, 404, 409, 413, 422].includes(error.status);
    if (currentJob.executionId) $('execution-id').value = currentJob.executionId;
  } finally { if (current === generation) setBusy(false); }
}
function finish(response) {
  if (job) job.terminal = true;
  $('progress').hidden = true;
  $('retry').hidden = true;
  $('execution-id').value = response.execution_id;
  renderReport(response);
  $('results').scrollIntoView({ behavior: 'instant', block: 'start' });
}
function table(columns, rows, rowAnchor) {
  if (!rows.length) return node('p', 'No records to show.', 'muted');
  const wrapper = node('div', undefined, 'table-wrap');
  const element = node('table'), head = node('thead'), header = node('tr'), body = node('tbody');
  for (const column of columns) {
    const th = node('th', column.label, column.money ? 'numeric' : undefined);
    th.scope = 'col'; header.append(th);
  }
  head.append(header);
  for (const row of rows) {
    const tr = node('tr');
    if (rowAnchor) tr.id = rowAnchor(row);
    for (const column of columns) {
      const td = node('td', undefined, column.money ? 'numeric' : undefined);
      if (column.render) column.render(td, row);
      else td.textContent = column.money ? amount(row[column.key]) : (row[column.key] ?? '—');
      tr.append(td);
    }
    body.append(tr);
  }
  element.append(head, body); wrapper.append(element); return wrapper;
}
function invoiceAnchor(id) { return 'invoice-receipt-' + encodeURIComponent(id); }
function renderInvoices() {
  const receipt = report?.result?.calculation_receipt;
  const filter = $('invoice-filter').value;
  const rows = (receipt?.invoices ?? []).filter(row => filter === 'ALL' || row.classification === filter);
  $('invoice-table').replaceChildren(table([
    { label: 'Invoice / customer', render(td, row) { td.append(node('strong', row.invoice_reference), node('small', row.customer_id + ' · ' + row.invoice_id)); } },
    { label: 'Currency', key: 'currency' }, { label: 'Billed', key: 'amount', money: true },
    { label: 'Net paid', key: 'net_paid', money: true }, { label: 'Outstanding', key: 'outstanding', money: true }, { label: 'Excess', key: 'excess', money: true },
    { label: 'Status / flags', render(td, row) { td.append(node('span', friendly(row.classification), 'badge ' + String(row.classification).toLowerCase())); for (const flag of row.flags ?? []) td.append(node('small', friendly(flag))); if (row.days_overdue) td.append(node('small', row.days_overdue + ' days overdue')); } }
  ], rows, row => invoiceAnchor(row.invoice_id)));
}
$('invoice-filter').addEventListener('change', renderInvoices);
function renderReport(response) {
  report = response;
  const result = response.result, receipt = result?.calculation_receipt;
  $('results').hidden = false;
  $('citations').hidden = false;
  $('result-content').hidden = false;
  $('download').hidden = false;
  const partial = response.status !== 'COMPLETE';
  $('result-status').className = 'result-banner' + (partial || receipt?.review_required ? ' warning' : '');
  $('result-status').textContent = partial
    ? 'The assistant could not finish this review (' + friendly(response.error_code ?? result?.error_code ?? 'ERROR') + '). Any available calculations and evidence are preserved below. You may submit a new review after resolving the problem.'
    : receipt?.review_required ? 'Reconciliation complete · Items need your review. No financial actions have been executed.' : 'Reconciliation complete · No calculation exceptions flagged. Review the policy coverage before making a decision.';
  $('result-meta').textContent = 'As of ' + (receipt?.as_of_date ?? '—') + ' · ' + response.execution_id
    + (result?.review_report?.policy_catalog_status === 'UNAVAILABLE' ? ' · Demo policy catalog unavailable' : '');
  if (response.allocation_confirmation) {
    const match = response.allocation_confirmation;
    $('result-meta').textContent += ' · Confirmed ' + match.payment_id + ' to ' + match.invoice_id
      + ' · Original review ' + match.source_execution_id;
  }
  $('totals').replaceChildren();
  for (const [currency, values] of Object.entries(receipt?.currency_totals ?? {})) {
    $('totals').append(node('div', currency + ' · exact amounts', 'currency-label'));
    const grid = node('div', undefined, 'totals-grid');
    for (const [field, label, helper] of [['invoiced', 'Invoiced', 'Total billed'], ['gross_received', 'Received', 'Before refunds'], ['refunded', 'Refunded', 'Accepted linked refunds'], ['outstanding', 'Outstanding', 'Open invoice balances'], ['excess', 'Excess', 'Above invoice amounts']]) {
      const card = node('div', undefined, 'metric ' + field);
      card.append(node('span', label), node('strong', amount(values[field])), node('small', helper)); grid.append(card);
    }
    $('totals').append(grid, node('p', 'Net received: ' + currency + ' ' + amount(values.net_received) + ' · Net unallocated: ' + currency + ' ' + amount(values.net_unallocated), 'result-meta'));
  }
  if (!receipt) $('totals').append(node('p', 'No completed calculation receipt is available for this execution.', 'muted'));
  $('invoice-filter').value = 'ALL'; renderInvoices();
  $('issues').replaceChildren();
  for (const issue of receipt?.issues ?? []) {
    const item = node('div', undefined, 'issue'), text = node('div');
    text.append(node('strong', friendly(issue.code) + ' · ' + (issue.record_ids ?? []).join(', ')), node('p', issue.details));
    item.append(node('span', '!', 'issue-symbol'), text); $('issues').append(item);
  }
  const flaggedInvoices = receipt?.invoices?.filter(row => row.flags?.length) ?? [];
  if (!(receipt?.issues ?? []).length) $('issues').append(node('p', flaggedInvoices.length ? flaggedInvoices.length + ' invoices have review flags; see their status above.' : 'No additional calculation issues were reported.', 'muted'));
  const missing = result?.policy_evidence?.missing_topics ?? [];
  if (missing.length) $('issues').append(node('p', 'Policy coverage is missing for: ' + missing.map(item => item.currency + ' / ' + friendly(item.topic)).join(', ') + '.', 'notice'));
  $('payment-table').replaceChildren(table([
    { label: 'Payment', key: 'payment_id' }, { label: 'Reference', key: 'invoice_reference' }, { label: 'Customer', key: 'customer_id' }, { label: 'Currency', key: 'currency' }, { label: 'Amount', key: 'amount', money: true }, { label: 'Refunded', key: 'refunded', money: true },
    { label: 'Allocation / review', render(td, row) { td.append(node('span', friendly(row.allocation_status))); if (row.potential_duplicate) td.append(node('small', 'Potential duplicate')); if (row.review_reason) td.append(node('small', friendly(row.review_reason))); } }
  ], receipt?.payments ?? []));
  $('refund-table').replaceChildren(table([
    { label: 'Refund', key: 'refund_id' }, { label: 'Payment', key: 'payment_id' }, { label: 'Invoice', key: 'invoice_id' }, { label: 'Currency', key: 'currency' }, { label: 'Amount', key: 'amount', money: true }, { label: 'Refunded on', key: 'refunded_on' }
  ], receipt?.refunds ?? []));
  $('explanation').textContent = result?.model_summary || result?.model_explanation || (
    result?.explanation_verification === 'MODEL_NARRATIVE_UNAVAILABLE'
      ? 'Ollama could not produce a supported explanation. Check llama3.2:latest and refer to the calculation receipt.'
      : result?.explanation_verification === 'WITHHELD_NUMERIC_CONTENT'
      ? 'The generated note was withheld because it included numeric content. The calculation and cited next steps are shown above.'
      : 'No completed assistant explanation is available. Review the calculation receipt and retrieved evidence directly.');
  $('explanation-source').hidden = !result?.model_explanation;
  if (result?.model_explanation_format === 'VERIFIED_INVOICE_EXPLANATION') {
    $('explanation-source').textContent = result.model_prioritized_invoices ? 'AI-prioritized' : 'Receipt-based';
  } else if (result?.model_explanation_format === 'RECEIPT_FACTS_AND_AI_ACTIONS') {
    $('explanation-source').textContent = result.model_findings?.length ? 'Receipt facts · AI next steps' : 'Receipt facts';
  } else {
    $('explanation-source').textContent = 'AI generated';
  }
  const explanationAvailable = !partial && Boolean(result?.model_explanation);
  $('evaluation-panel').hidden = !receipt && !explanationAvailable;
  $('question-panel').hidden = !receipt;
  const scores = result?.response_evaluation;
  renderEvaluation({ status: scores?.evaluation_method === 'RECEIPT_AND_POLICY_V6' ? 'COMPLETE' : 'READY', scores,
    reason: explanationAvailable ? undefined : 'COMPLETED_EXPLANATION_REQUIRED' });
  const evidence = result?.policy_evidence;
  const reviewPlan = result?.review_report;
  const sections = reviewPlan?.policy_sections ?? [];
  const passages = new Map((reviewPlan?.planning_status && result?.model_explanation_format !== 'RECEIPT_FACTS_AND_AI_ACTIONS'
    ? [] : evidence?.passages ?? [])
    .map(item => [item.source_reference, item]));
  for (const section of sections) {
    if (!passages.has(section.source_reference)) passages.set(section.source_reference, section);
  }
  const indexed = [...passages.values()];
  const citationIndex = new Map(indexed.map((item, index) => [item.source_reference, { item, index }]));
  renderCitations({ business_entity: 'DEMO_ENTITY', jurisdiction: 'DEMO_ONLY', ...evidence, passages: indexed });
  const generated = result?.model_findings ?? [];
  const byFinding = new Map(generated.map(row => [row.finding_id, row]));
  const displayFindings = reviewPlan?.planning_status
    ? reviewPlan.findings.map(row => byFinding.get(row.finding_id) ?? row)
    : generated;
  renderFindings(displayFindings, citationIndex, reviewPlan?.planning_status);
  if (result?.invoice_explanation?.length) {
    renderGroundedExplanation(result.invoice_explanation, citationIndex, result.model_explanation);
  }
}

function renderGroundedExplanation(invoices, citations, scoredText) {
  const container = $('explanation');
  container.replaceChildren();
  for (const invoice of invoices) {
    const section = node('div', undefined, 'grounded-invoice');
    section.append(node('h4', invoice.invoice_reference), node('p', invoice.observation));
    const list = node('ul');
    for (const step of invoice.next_steps) {
      const item = node('li');
      item.append(node('p', step.text));
      const sources = node('div', undefined, 'grounded-sources');
      const receipt = node('a', 'Receipt · ' + invoice.invoice_reference);
      receipt.href = '#' + encodeURIComponent(invoiceAnchor(step.receipt_invoice_id));
      receipt.addEventListener('click', () => {
        $('invoice-filter').value = 'ALL';
        renderInvoices();
      });
      sources.append(receipt);
      for (const reference of step.policy_references) {
        const citation = citations.get(reference);
        if (!citation) continue;
        const link = node('a', citation.item.policy_id + ' §' + citation.item.section_id);
        link.href = '#citation-' + (citation.index + 1);
        sources.append(link);
      }
      item.append(sources);
      list.append(item);
    }
    section.append(list);
    container.append(section);
  }
  for (const paragraph of (scoredText ?? '').split('\n\n').slice(invoices.length)) {
    container.append(node('p', paragraph));
  }
}

const evaluationMessages = {
  COMPLETED_EXPLANATION_REQUIRED: 'Faithfulness and Recall need a completed assistant explanation. Rerun the review to generate one.',
  EVALUATOR_SETUP_REQUIRED: 'The local response evaluator needs its one-time setup.',
  SCORING_CONTEXT_TOO_LARGE: 'This review is too large for the local scorer. Use a smaller batch to score its explanation.',
  SCORING_TIMED_OUT: 'Scoring reached the five-minute limit. The review is saved. Score a smaller set of records to try again.',
  EVALUATION_FAILED: 'The evaluator could not score this explanation. Retry scoring from this review.',
};

function renderEvaluation(state) {
  const button = $('score-explanation');
  const output = $('evaluation-scores');
  const scores = state.scores;
  const sectionCount = scores?.evaluator_baseline?.policy_section_count
    ?? scores?.explanation_baseline?.policy_section_count ?? scores?.comparison?.after_sections;
  output.replaceChildren();
  $('evaluation-claims').hidden = !scores?.claim_assessments?.length;
  $('claim-list').replaceChildren();
  button.hidden = state.status === 'COMPLETE' || state.reason === 'COMPLETED_EXPLANATION_REQUIRED';
  button.disabled = state.status === 'PENDING';
  button.textContent = state.status === 'PENDING' ? 'Scoring…'
    : scores ? 'Rescore explanation' : 'Score explanation';
  $('evaluation-setup-link').hidden = state.reason !== 'EVALUATOR_SETUP_REQUIRED';
  $('evaluation-status').textContent = evaluationMessages[state.reason]
    ?? (state.status === 'PENDING' ? 'The local model is scoring the explanation. This can take several minutes.'
      : scores ? (scores.reference_source === 'RECEIPT' ? 'Scored against the calculated findings for this review'
        : sectionCount ? `Scored with ${sectionCount} verified policy sections` : 'Scored locally')
        + ` · IAT Evaluation SDK ${scores.evaluation_sdk} · ${scores.judge_model}` : '');
  if (!scores) return;
  const percent = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 });
  const metrics = [
    ['Faithfulness', scores.faithfulness, 'How well the evidence supports the explanation’s claims'],
    ['Recall', scores.recall, scores.reference_source === 'RECEIPT'
      ? 'How many of this review’s expected findings the explanation covers'
      : 'How much of the expected answer the explanation covers'],
  ];
  for (const [label, value, description] of metrics) {
    const card = node('div', undefined, 'metric');
    card.append(node('span', label), node('strong', percent.format(value)), node('small', description));
    output.append(card);
  }
  if (scores.claim_assessments?.length) {
    const flagged = scores.claim_assessments.filter(item => item.status !== 'SUPPORTED');
    $('claim-summary').textContent = 'Claim assessments · ' + flagged.length + ' of ' + scores.claim_assessments.length + ' flagged by the judge';
    for (const item of [...flagged, ...scores.claim_assessments.filter(item => item.status === 'SUPPORTED')]) {
      const row = node('li');
      row.append(node('strong', friendly(item.status)), node('span', item.claim));
      $('claim-list').append(row);
    }
  }
}

$('evaluation-setup-link').addEventListener('click', () => { $('quick-start').open = true; });
$('score-explanation').addEventListener('click', async () => {
  if (!report || $('score-explanation').disabled) return;
  const current = generation;
  const review = report;
  const path = '/api/runs/' + review.execution_id + '/evaluation';
  renderEvaluation({ status: 'PENDING', scores: review.result.response_evaluation });
  try {
    let state = await api(path, { method: 'POST', body: '{}' });
    const deadline = Date.now() + 295000;
    while (state.status === 'PENDING' && current === generation && report === review && Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 3000));
      if (current !== generation || report !== review) return;
      state = await api(path);
    }
    if (current !== generation || report !== review) return;
    if (state.status === 'PENDING') state = { ...state, status: 'ERROR', reason: 'SCORING_TIMED_OUT' };
    if (state.status === 'COMPLETE') review.result.response_evaluation = state.scores;
    renderEvaluation(state);
  } catch (error) {
    if (current !== generation || report !== review) return;
    renderEvaluation({ status: 'ERROR', scores: review.result.response_evaluation });
    $('evaluation-status').textContent = error.message;
  }
});
$('question-form').addEventListener('submit', async event => {
  event.preventDefault();
  const review = report, current = generation;
  const button = $('ask-question'), field = $('review-question'), status = $('question-status');
  if (!review || button.disabled) return;
  const question = field.value.trim();
  if (!question) { status.textContent = 'Enter a question about this review.'; return; }
  button.disabled = true;
  status.textContent = 'Asking the local model…';
  try {
    const result = await api('/api/runs/' + review.execution_id + '/questions', {
      method: 'POST', body: JSON.stringify({ question }),
    }, 110000);
    if (current !== generation || report !== review) return;
    const item = node('article', undefined, 'question-answer');
    item.append(node('h4', question), node('p', result.answer));
    if (result.sources.length) item.append(node('small', 'Sources · ' + result.sources.join(', ')));
    $('question-answers').append(item);
    if (result.sources.length && field.value.trim() === question) field.value = '';
    status.textContent = result.sources.length ? 'Answer ready.' : 'No verified answer.';
  } catch (error) {
    if (current !== generation || report !== review) return;
    status.textContent = error instanceof ApiError ? error.message : 'The answer did not arrive. Please try again.';
  } finally {
    if (current === generation && report === review) button.disabled = false;
  }
});
function renderFindings(findings, citationIndex, planningStatus) {
  $('review-plan').hidden = !findings?.length;
  const container = $('review-findings'); container.replaceChildren();
  if (planningStatus === 'UNAVAILABLE') {
    container.append(node('p', 'Ollama did not produce a usable recommendation plan for this review. Run a fresh review to retry.', 'muted'));
    return;
  }
  if (findings?.length && !findings.some(finding => finding.suggested_action)) {
    container.append(node('p', 'Ollama did not generate a next step with a valid policy citation for this review.', 'muted'));
  }
  for (const finding of findings ?? []) {
    const row = node('article', undefined, 'review-finding');
    const content = node('div', undefined, 'finding-text');
    const label = planningStatus
      ? (finding.priority ? 'Priority ' + finding.priority + ' · ' : 'Unranked · ')
      : '';
    content.append(node('strong', label + friendly(finding.code) + ' · ' + finding.record_ids.join(', ')));
    if (finding.observation) content.append(node('p', finding.observation));
    if (finding.suggested_action) content.append(node('p', finding.suggested_action));
    const links = node('div', undefined, 'finding-citations');
    for (const reference of finding.policy_references) {
      const citation = citationIndex.get(reference);
      if (!citation) continue;
      const { item, index } = citation;
      const link = node('a', item.policy_id + ' v' + item.version + ' §' + item.section_id);
      link.href = '#citation-' + (index + 1);
      links.append(link);
    }
    if (links.children.length) content.append(links);
    if (finding.priority && finding.policy_coverage === 'INSUFFICIENT_EVIDENCE') {
      content.append(node('p', 'The planner did not select a supporting policy section.', 'muted'));
    }
    row.append(content); container.append(row);
  }
}
function renderCitations(evidence) {
  const container = $('citation-content'); container.replaceChildren();
  const passages = evidence?.passages ?? [];
  $('citation-count').textContent = passages.length + ' source passages';
  if (!passages.length) container.append(node('div', 'No policy passages were retrieved for this execution. The calculation alone does not establish policy approval.', 'panel citation-empty'));
  passages.forEach((passage, index) => {
    const card = node('article', undefined, 'panel citation-card');
    card.id = 'citation-' + (index + 1);
    const head = node('div', undefined, 'citation-head');
    head.append(node('span', passage.policy_id + ' · §' + passage.section_id, 'citation-id'), node('span', 'Version ' + passage.version, 'citation-version'));
    const details = node('details'), list = node('dl');
    for (const [label, value] of [['Source', passage.source_reference], ['Effective', passage.effective_from + ' to ' + (passage.effective_to ?? 'open ended')], ['Scope', (evidence?.business_entity ?? '—') + ' · ' + passage.scope_currency + ' · ' + (evidence?.jurisdiction ?? '—')], ['Source SHA-256', passage.source_sha256], ['Reviewed SHA-256', passage.reviewed_sha256]]) list.append(node('dt', label), node('dd', value));
    details.append(node('summary', 'Source details & provenance'), list);
    card.append(head, node('h3', passage.title), node('p', passage.heading ?? (passage.topics ?? [passage.topic]).map(friendly).join(' · '), 'topics'), node('blockquote', passage.text), details);
    container.append(card);
  });
}
$('download').addEventListener('click', () => {
  if (!report) return;
  const url = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: 'application/json' }));
  const link = node('a'); link.href = url; link.download = 'reconcileai-' + report.execution_id + '.json';
  document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
});
async function health() {
  const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch('/api/health', { cache: 'no-store', signal: controller.signal });
    const data = await response.json();
    if (!response.ok || data.service !== 'ReconcileAI' || data.status !== 'OK') throw new Error();
    $('service-status').textContent = 'Local service ready';
  } catch { $('service-status').textContent = 'Service unavailable'; $('service-status').classList.add('offline'); }
  finally { clearTimeout(timer); }
}
health();
