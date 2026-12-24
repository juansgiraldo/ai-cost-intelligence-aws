"""Batch processing of registered evidence: deciding what is ready to be processed.

Registration records that an object version arrived. This package judges, from those
registrations, whether a source's input set is ready, as `readiness` does for one CUR 2.0
export execution. It reads registrations and the bytes of the manifest it selects; it
writes nothing, claims nothing and parses no data file.

It uses the standard library, the registration records and claim conditions in
`ingestion`, and the CUR delivery parser's manifest reader, so that readiness and parsing
read a manifest the same way. It reaches no network library.
"""
