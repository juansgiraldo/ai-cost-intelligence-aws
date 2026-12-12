"""The model catalog: how source model names resolve to canonical models."""

from dataclasses import dataclass

from ai_cost_intelligence.contracts.pricing import PricingMetric

__all__ = ["CatalogModel", "ModelCatalog"]


@dataclass(frozen=True, kw_only=True)
class CatalogModel:
    canonical_model_id: str
    provider: str
    channel: str
    model_channel_id: str
    provider_model_ids: tuple[str, ...]
    gateway_model_names: tuple[str, ...]
    billing_usage_types: tuple[tuple[str, PricingMetric], ...]


@dataclass(frozen=True, kw_only=True)
class ModelCatalog:
    """Resolve source model names. An unlisted name resolves to None, never to a guess."""

    profile: str
    catalog_version: str
    synthetic: bool
    models: tuple[CatalogModel, ...]

    def for_provider_model_id(self, provider_model_id: str) -> CatalogModel | None:
        return next((m for m in self.models if provider_model_id in m.provider_model_ids), None)

    def for_gateway_model_name(self, gateway_model_name: str) -> CatalogModel | None:
        return next((m for m in self.models if gateway_model_name in m.gateway_model_names), None)

    def for_billing_usage_type(self, usage_type: str) -> tuple[CatalogModel, PricingMetric] | None:
        for model in self.models:
            for name, metric in model.billing_usage_types:
                if name == usage_type:
                    return model, metric
        return None
