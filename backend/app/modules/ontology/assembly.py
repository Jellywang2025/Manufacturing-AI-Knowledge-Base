from app.modules.ontology.access import MAPPING_PERMISSIONS, RULING_PERMISSIONS
from app.modules.ontology.router_mapping import router as mapping_router
from app.modules.ontology.router_ruling import router as ruling_router

ONTOLOGY_ROUTERS = (mapping_router, ruling_router)
ONTOLOGY_PERMISSIONS = MAPPING_PERMISSIONS | RULING_PERMISSIONS
