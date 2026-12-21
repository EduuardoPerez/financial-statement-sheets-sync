# Controlled-copy import writes

This writer is limited to a reviewed copy of the 2026 budget workbook. Store
its spreadsheet ID, OAuth client JSON, refresh token, source package, preview,
and detailed readback log in ignored private paths such as `output/`. The OAuth
client JSON is the downloaded Google Cloud **Desktop app** client configuration:
its top-level `installed` object contains `client_id`, `client_secret`, and
`redirect_uris`. A reconciliation manifest, historical snapshot, import preview,
or `test-copy.json` is not an OAuth client. Never put credentials in Git. The
writer does not select a spreadsheet or approve a proposal on its own. It
accepts the spreadsheet ID through `GoogleSheetsGateway`, plus an external
`approved_digest` and explicit `approved_keys`.

## Control tab

The hidden `_Import Control` tab has three columns, with headers in row 1:

| A | B | C |
| --- | --- | --- |
| `import_key` | physical `row` in `Transacciones ARS` | exact signed `allocation` |

Each `(import_key, row)` pair occupies one row. A charge split across two budget
rows therefore has two control records; multiple charges on one budget row have
different keys and the same row number. Records are contiguous from row 2.
Initialize the tab only on the private copy, after review of its structure.
Do not sort, edit, or remove control records by hand. If the tab is changed,
stop and rebuild the preview after investigating the discrepancy.

## Review and approval

1. Read the copy into a current historical snapshot with
   `GoogleSheetsGateway.read()`. Build an import preview from the current
   package, result, rules, registry, choices, that snapshot, and the current
   `_Import Control` relations and verified free-row inventory. Keep the complete
   artifact private.
2. Review every selected proposal, its source evidence, sign, exact allocation,
   exact `target_row` and amount for each category in a create, month and cutoff effects, manual fields,
   and unresolved conflicts. Confirm that every selected action is `create`, `link`,
   or `correction`. Pending actions never write. For a shared-row correction,
   approve every charge involved in that row.
3. Record approval separately as the literal `preview_digest` and the exact
   `import_key` list. Pass these to `apply_import_preview` along with the same
   inputs. The preview's `review_inputs_digest` binds the package,
   reconciliation result, rules, registry, and choices separately from the
   sheet state. An approval for one preview cannot be reused for a rebuilt
   preview, including one built after this digest was added.
4. The writer reads the destination again, verifies the preview, checks control
   relations and free rows, and sends one `spreadsheets.batchUpdate` for the
   selected group. It reads back the input cells and control records before
   returning `applied`. Creation writes A:E and G:H of the approved free row.
   Linkage writes only control records. Amount correction writes only D once per
   row. A separate reviewed statement cutoff correction writes only G. Spill
   formulas in F and I:K and unrelated manual values remain untouched.

The target row's date is sent as a Sheets date serial so dependent `YEAR` and
`MONTH` formulas continue to work. The entered amount is numeric. The writer
does not change formatting or validation rules on existing cells. Confirm that
free rows inherit the required date format and C, E, G, H validations before
approving a create. A protected or otherwise incompatible range needs a new
write map and a fresh preview before proceeding. A correction stays pending if
its row already has a live control allocation; investigate all linked charges
before changing a shared manual amount.
An empty transaction row that already has any control relation is not a free
target. The writer rejects that inconsistency before a new write and rejects
another key on an approved created row during recovery.

Keep the controlled copy exclusive to this run while applying a preview: close
other editors and do not run another importer for the same copy. The Sheets API
has no compare-and-swap guard across the read and batch update, so a concurrent
edit in that interval cannot be ruled out by the writer's readback. If exclusive
access cannot be assured, stop before writing.

## Readback and uncertain results

Keep a private log of the approved digest, keys, response status, before and
after formulas and effective values, validation and protection metadata, and
budget and card totals. Compare the split's exact Decimal sum before any
display rounding. Check the budget sign in the selected month and the card
total in its intended cutoff. For unresolved allocation, keep rows and manual
categories intact. A wallet funding signal must not add another expense.

If an API call times out or readback differs, treat the result as uncertain.
Read the remote control key before retrying. `apply_import_preview` returns
`already_applied` only when the review inputs still match and all selected
relations and their affected input cells match the approved effect. A retry
does not require the sheet's pre-write snapshot or free-row inventory. A
numeric date or amount replaced by equal-looking text is a changed effect.
A partial, conflicting, or changed state raises an error. Stop, investigate,
and build a new preview; never blindly repeat the batch. Sheets applies
requests in one batch together, but a
collaborator can change the observed state after the batch.

The production workbook is outside this workflow. The controlled-copy tests
need a separate explicit approval naming the preview digest and selected keys.
