"""Hosted model providers for the analyst's conversations.

Each provider is configured offline first, in a module that imports nothing optional, so
the command line can refuse a configuration before anything is imported, read or contacted.
Its adapter, the only code that imports the provider's SDK, builds a chat model the agent's
graph uses through LangChain's interface, and creates the SDK client only once the user
has agreed to send data to the provider.
"""
