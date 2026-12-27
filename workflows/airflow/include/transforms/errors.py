# include/transforms/errors.py


class TransformError(ValueError):
    """A transform is misconfigured, doesn't fit the contract, or returned rows of the wrong shape"""
