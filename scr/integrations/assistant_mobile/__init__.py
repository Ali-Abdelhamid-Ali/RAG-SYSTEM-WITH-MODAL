"""The mobile assistant API: the ``eye_college.api.assistant.ask`` contract over the RAG core (WS3).

Slices (review-fix-a, CLAUDE.md §10-§11): the logic is ``answering``, the
token check ``raven``, and the wiring the composition root.

* ``contract.py``     -- the wire contract and the one status mapping table (pure; ``answering``)
* ``settings.py``     -- ``AssistantMobileSettings``, read once at startup (``answering``)
* ``store.py``        -- ``rag_mobile_assistant_turns`` and the turn's job (``answering``)
* ``service.py``      -- ask / one turn / list, over its own ports (``answering``)
* ``delivery.py``     -- ``MobileStoredDelivery``, the mobile ``DeliveryPort`` (``answering``)
* ``routes.py``       -- the three HTTP handlers (``answering``)
* ``auth.py``         -- bearer-token identity through ``frappe.auth.get_logged_user`` (``raven``)
* ``channel.py``      -- the dispatcher's mobile history and delivery router (composition root)
* ``citations.py``    -- the turn's displayed citations across slices (composition root)
* ``composition.py``  -- the port adapters, the service and route wiring (composition root)

Mounted only with ``ASSISTANT_MOBILE_API_ENABLED=true``.
"""
