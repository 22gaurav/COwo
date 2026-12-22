def estimate_tokens(text: str) -> int:
    """Provider-neutral estimate that leans high: about 3 UTF-8 bytes per token.

    It sizes reservations and compaction only. Settlement uses the counts the provider reports.
    """
    return max(1, -(-len(text.encode("utf-8")) // 3))
