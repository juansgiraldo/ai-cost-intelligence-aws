"""The conversational agent over the analyst's tools, built with LangGraph.

`graph` runs a conversation, `resume` rebuilds and checks one from a checkpoint, `store`
keeps checkpoints in a session database and `session` opens, resumes, lists and forgets
stored conversations. Without a session database nothing is written.

This package needs the optional `agent` dependencies. The analyst modules beside it stay
plain Python, and nothing outside this package imports LangGraph or LangChain.
"""
