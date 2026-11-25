"""ESPHome native API message definitions, vendored from aioesphomeapi 46.22.0 (MIT,
see LICENSE) so a Gizmo needs only Alpine's py3-protobuf - no pip install.

MESSAGE_TYPE_TO_PROTO is rebuilt from each message's (id) option, which is where
aioesphomeapi's own table comes from. To update: copy api_pb2.py and api_options_pb2.py
from a newer aioesphomeapi (they must suit the protobuf runtime on the Gizmo).
"""
from . import api_options_pb2, api_pb2

MESSAGE_TYPE_TO_PROTO = {}
for _name, _desc in api_pb2.DESCRIPTOR.message_types_by_name.items():
    _opts = _desc.GetOptions()
    if _opts.HasExtension(api_options_pb2.id):
        MESSAGE_TYPE_TO_PROTO[_opts.Extensions[api_options_pb2.id]] = getattr(api_pb2, _name)
