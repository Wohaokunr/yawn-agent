"""Task-owned model bindings. Core users load no optional packages."""

from __future__ import annotations

from contextlib import AsyncExitStack
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    from yawn_inference import Route as Route

    from ..model import Model


def _custom(value: Model | Route) -> TypeGuard[Model]:
    return hasattr(value, "complete")


def check_model(value: Model | Route | None) -> None:
    if value is None:
        return
    if _custom(value):
        # Inspect the callable once per definition, not on every model round.
        if isinstance(value, type) or not iscoroutinefunction(value.complete):
            raise TypeError("Expected a model instance with async complete(request)")
        return
    try:
        from yawn_inference import Route
    except ModuleNotFoundError as exc:
        if exc.name != "yawn_inference":
            raise
        raise TypeError(
            "Expected a Model. Install yawn-agent[inference] to use Route."
        ) from None
    if not isinstance(value, Route):
        raise TypeError(
            "Expected a model with async complete(request) or a yawn_inference.Route"
        )


class Models(AsyncExitStack):
    """One task tree shares connections, never requests or session state."""

    def __init__(self) -> None:
        super().__init__()
        self._routes: dict[Route, Model] = {}

    def bind(self, source: Model | Route) -> Model:
        if _custom(source):
            return source
        from yawn_inference import Client, Route

        from .inference import InferenceModel

        assert isinstance(source, Route)
        if source not in self._routes:
            # No await between lookup and publication, including the SDK pool's get().
            client = Client({"default": source})
            self.push_async_callback(client.close)
            self._routes[source] = InferenceModel(client)
        return self._routes[source]
