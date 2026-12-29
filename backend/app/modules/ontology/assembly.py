from app.modules.ontology.access import MAPPING_PERMISSIONS, RULING_PERMISSIONS
from app.modules.ontology.object_access import OBJECT_PERMISSIONS
from app.modules.ontology.router_mapping import router as mapping_router
from app.modules.ontology.router_metrics import router as metrics
from app.modules.ontology.router_objects import forms
from app.modules.ontology.router_objects import router as objects
from app.modules.ontology.router_ruling import router as ruling_router

ONTOLOGY_ROUTERS = (mapping_router, ruling_router, objects, forms, metrics)
ONTOLOGY_PERMISSIONS = MAPPING_PERMISSIONS | RULING_PERMISSIONS | OBJECT_PERMISSIONS
