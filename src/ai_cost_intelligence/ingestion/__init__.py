"""Registration of raw evidence files as they arrive in S3.

Each object version an "Object Created" event reports is recorded once, by bucket, key and
version id, with its S3 facts, its computed digest and its classification from a reviewed
route configuration, as `docs/raw-object-registration.md` specifies. Registration decides
what arrived; it never decides that anything is ready, complete or final.

This package uses the standard library only. It reaches object storage and the registry
through the protocols in `protocols`, with in-memory stand-ins in `memory`.
"""
