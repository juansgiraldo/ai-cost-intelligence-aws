"""The shared vocabulary of a scenario's files, used by the scenario loader and the parsers.

These modules define how scenario JSON is read strictly, what a usage source and a billing
revision declare, the model catalog that resolves source model names, and the check of a
revision's parsed lines against its declaration. They load no scenario and run nothing.
They depend only on the contracts and the standard library, so the source parsers can use
them without depending on the application workflow that loads and runs a scenario.
"""
