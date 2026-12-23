# Change approvals

Use two-person approval when an operator may propose a change to an existing record and a different authorized operator must review it before it takes effect. For example, a staff member can propose a new due date for a task. A team lead sees the original and proposed date, the requester, and the reason, then approves or rejects it.

## Set up the table

Enable [audit history](audit.md) and define the approval table in your application metadata. Create it with an application migration before deploying the configuration. Use the same transaction-capable database for the records, audit entries, and requests.

```python
from starlette.requests import Request

from hxadmin import HxAdmin, ModelView, define_approval_table, define_audit_table

from myapp.models import Base, Task

audit_table = define_audit_table(Base.metadata)
approval_table = define_approval_table(Base.metadata)

admin = HxAdmin(
    app,
    session=get_session,
    auth=current_admin_user,
    audit_table=audit_table,
    audit_actor=lambda user: str(user.id),
    approval_table=approval_table,
)


@admin.register
class TaskView(ModelView[Task]):
    model = Task
    audit_fields = ("title", "due_date")
    approval_fields = ("due_date",)

    def is_approval_allowed(self, request: Request, obj: Task) -> bool:
        return request.state.hxadmin_user.is_manager
```

`define_approval_table` defines `hxadmin_approval` and a queue index. It accepts `name` and `schema` keyword arguments. Use a stable, unique `audit_actor` ID for each person. hxadmin uses it to prevent self-review and identify the requester and reviewer.

Choose writable scalar edit fields with built-in widgets and include each one in `audit_fields`. Non-nullable booleans are supported. Primary and foreign keys, version columns, computed columns, password controls, JSON, files, and relationships stay outside `approval_fields`. Register one view per approval-enabled model.

## Request and review changes

1. Open a record and choose **Request a change**. Update the fields you want to change, enter a reason, and submit. The request stores the original and proposed values. The live record keeps its current values.
2. Open **Change requests** from the model list. The queue shows pending requests by default. **All requests** also shows completed decisions. Requesters see their own requests and reviewers see requests for records they can review.
3. Open a request and choose **Approve and apply** or **Reject**. Approval applies the reviewed values and records the reviewer, decision, and audit entry in one transaction. Rejection records the decision and leaves the record alone.

Both participants need current view and edit permission, record edit permission, and access through `get_query(request)`. The reviewer must also pass `is_approval_allowed(request, obj)`, which defaults to denying review. Use already loaded attributes in this hook. An eligible reviewer can submit their own request for someone else to review.

When [change reversal](audit.md#reverse-a-change) is enabled, a historical change to an approval field can be submitted from the History tab. Any other fields included in that reversal are part of the same request. The review shows the source audit entry and the complete proposed change. Reversal permissions and the preview baseline are rechecked on approval.

Fields requiring approval appear read-only in existing-record forms and inlines. They are excluded from list-cell edits and import update columns. Create forms and imported creates apply their ordinary create permissions and validation. Custom actions, custom pages, application save hooks, and direct database writes are application code. Apply your business rules to any of those paths that can write the protected fields.

## Validation and conflicts

`validate_write` runs on submission for the requester and again at approval for the reviewer, with the changed fields in `proposal.values`. Applying an approved request calls `on_save` for the reviewer before flush. Keep transaction control with hxadmin. A validation or database failure rolls back the write and leaves the request pending. If a save hook or database conversion changes a reviewed value, approval rolls back.

If an audited change or a change to any approval field intervenes, approval closes the request as **Stale** and requires a new proposal. The database serializes competing decisions so each request applies at most once. Use scope queries that can lock the target row on your database. Keep audit history available while requests are pending, and keep record keys and view identities stable. The request table stores the reason and proposed values, so include only fields that authorized reviewers may see and apply your application's retention rules to it.

## Try it in the ORM demo

1. Run `make demo`. Sign in as `grace@example.com` with password `demo` and open a task in the **Website** project.
2. Choose **Request a change**, enter a new due date and a reason, and submit.
3. Sign in as `ada@example.com` with the same password. Open **Tasks → Change requests**, select the request, and choose **Approve and apply**.
4. Open the task to see the new due date and check **History** for the reviewer’s change.
