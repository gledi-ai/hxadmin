from importlib.metadata import version

from hxadmin.actions import ActionResult, action
from hxadmin.admin import HxAdmin
from hxadmin.audit import define_audit_table
from hxadmin.fields import ExtraField, Field, RelationField
from hxadmin.forms import FormError
from hxadmin.pages import Page
from hxadmin.views import BadgeTone, ModelOperation, ModelView

__version__ = version("hxadmin")
__all__ = [
    "ActionResult",
    "BadgeTone",
    "ExtraField",
    "Field",
    "FormError",
    "HxAdmin",
    "ModelOperation",
    "ModelView",
    "Page",
    "RelationField",
    "__version__",
    "action",
    "define_audit_table",
]
