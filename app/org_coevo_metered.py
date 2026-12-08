"""CoEvo's route and metadata adapters with host-metered network requests for leased tasks."""

import os
from org_knowledge import enc, fail
from org_model_budget import reserve


class Adapter:
    def __init__(self, runtime, algorithm):
        self.runtime, self.algorithm = runtime, algorithm
        self.base = os.getenv("CONTEXTRAIL_COEVO_MODEL_URL", "").rstrip("/")

    def model(self, role, prompt, data):
        name = os.getenv("CONTEXTRAIL_COEVO_" + role + "_MODEL") or os.getenv(
            "CONTEXTRAIL_COEVO_MODEL"
        )
        if not self.base or not name:
            return None
        body = {
            "model": name,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": enc(data)},
            ],
        }
        reserve(body, output=True)
        return self.runtime.invoke(self.base + "/chat/completions", body, chat=True)

    def embed(self, value):
        name = os.getenv("CONTEXTRAIL_COEVO_EMBEDDING_MODEL")
        if not name:
            return self.runtime.embed(value)
        body = {"model": name, "input": value}
        reserve(body)
        result = self.runtime.invoke(self.base + "/embeddings", body)
        try:
            vector = result["data"][0]["embedding"]
        except (KeyError, IndexError, TypeError):
            fail(502, "Embedding unavailable")
        if not self.algorithm.finite_vector(vector):
            fail(502, "Invalid embedding")
        return vector

    def route_for(self, query, provided=None):
        if provided is None:
            provided = self.model(
                "ROUTE",
                "Return route_prior, dense_queries, sparse_queries, keywords and confidence.",
                query,
            )
        route = self.algorithm.plan(query, provided)
        return route, [self.embed(q) for q in route["dense_queries"]]

    def make_meta(self, text, trajectory, t, provided=None):
        item = provided
        if item is None:
            item = self.model(
                "MEMORY", "Distill content, description and keywords.", trajectory
            )
        if not item:
            item = {
                "description": text,
                "content": text,
                "keywords": self.algorithm.words(text)[:32],
            }
        if not isinstance(item, dict) or not isinstance(item.get("description"), str):
            fail(400, "Invalid graph observation")
        return self.runtime.make_meta(
            text, trajectory, t, {**item, "vector": self.embed(item["description"])}
        )

    def time_links(self, graph, step, provided=None):
        return self.runtime.time_links(graph, step, provided or [])
