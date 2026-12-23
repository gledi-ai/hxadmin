from importlib.metadata import version

from hxadmin.actions import ActionResult, action
from hxadmin.admin import HxAdmin
from hxadmin.advanced_filters import CustomFilter, FilterGroup, FilterRule
from hxadmin.approvals import define_approval_table
from hxadmin.audit import define_audit_table
from hxadmin.dashboard import Chart, Dashboard, DataTable, MetricCard, ReportContext
from hxadmin.field_choices import (
    ChoiceContext,
    ChoiceOperation,
    FieldChoice,
    FieldChoices,
    ForwardConst,
    ForwardField,
    ForwardSpec,
    RelationChoices,
)
from hxadmin.field_permissions import FieldAccess, FieldOperation, FieldPermission
from hxadmin.fields import (
    CollectionField,
    ExtraField,
    Field,
    FileField,
    FormWidget,
    ImageField,
    ListField,
    RelationField,
)
from hxadmin.form_layout import FormLayout, FormRow, FormSection, FormTab, FormTabs
from hxadmin.forms import FormError
from hxadmin.list_presets import ListPreset
from hxadmin.pages import Page
from hxadmin.saved_views import define_saved_views_table
from hxadmin.storage import FileStorage, LocalFileStorage
from hxadmin.tables import TableView
from hxadmin.views import BadgeTone, ModelOperation, ModelView, RecordOperation
from hxadmin.write_policy import WriteParent, WriteProposal

__version__ = version("hxadmin")
__all__ = [
    "ActionResult",
    "BadgeTone",
    "Chart",
    "ChoiceContext",
    "ChoiceOperation",
    "CollectionField",
    "CustomFilter",
    "Dashboard",
    "DataTable",
    "ExtraField",
    "Field",
    "FieldAccess",
    "FieldChoice",
    "FieldChoices",
    "FieldOperation",
    "FieldPermission",
    "FileField",
    "FileStorage",
    "FilterGroup",
    "FilterRule",
    "FormError",
    "FormLayout",
    "FormRow",
    "FormSection",
    "FormTab",
    "FormTabs",
    "FormWidget",
    "ForwardConst",
    "ForwardField",
    "ForwardSpec",
    "HxAdmin",
    "ImageField",
    "ListField",
    "ListPreset",
    "LocalFileStorage",
    "MetricCard",
    "ModelOperation",
    "ModelView",
    "Page",
    "RecordOperation",
    "RelationChoices",
    "RelationField",
    "ReportContext",
    "TableView",
    "WriteParent",
    "WriteProposal",
    "__version__",
    "action",
    "define_approval_table",
    "define_audit_table",
    "define_saved_views_table",
]
