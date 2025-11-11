import re
from typing import List, Tuple

import pandas as pd


class TableParser:
    """
    Lightweight rule-based table classifier for fund reports.
    Improved to use headers + sample body rows with expanded keywords.
    """

    # Expanded keyword sets (lowercase)
    CAPITAL_KEYWORDS = {
        "capital", "capital call", "call", "call number", "capital contribution", "contribution",
        "paid-in", "paid in", "pic", "commitment", "committed", "subscription", "drawdown",
        "draw down", "notice", "due", "payable", "wire instructions"
    }
    DISTRIBUTION_KEYWORDS = {
        "distribution", "distributions", "distribute", "distributed", "proceeds", "return",
        "return of capital", "roc", "dpi", "dividend", "interest", "carry", "carried interest",
        "waterfall", "priority", "allocation", "repatriation"
    }
    ADJUSTMENT_KEYWORDS = {
        "adjust", "adjustment", "adjustments", "rebalance", "reclass", "reclassification",
        "reallocation", "recall", "recallable", "clawback", "refund", "true-up", "true up",
        "fx", "fx adjustment", "currency adjustment"
    }

    @classmethod
    def headers_text(cls, df: pd.DataFrame) -> str:
        try:
            headers = [str(h).lower() for h in df.columns]
            return " ".join(headers)
        except Exception:
            return ""

    @classmethod
    def body_text(cls, df: pd.DataFrame, max_rows: int = 10) -> str:
        try:
            sample = df.head(max_rows).astype(str).apply(lambda s: " ".join(s.values.tolist()), axis=1)
            return " ".join(sample.str.lower().tolist())
        except Exception:
            return ""

    @staticmethod
    def _count_occurrences(text: str, phrase: str) -> int:
        # Count approximate occurrences with word-boundary for phrases
        try:
            pattern = re.escape(phrase)
            return len(re.findall(pattern, text))
        except Exception:
            return 0

    @classmethod
    def _score_keywords(cls, text: str, keywords: set) -> float:
        score = 0.0
        for kw in keywords:
            if not kw:
                continue
            count = cls._count_occurrences(text, kw)
            if count:
                # exact phrase match gets 2.5 each occurrence
                score += 2.5 * count
                continue
            # fuzzy contains per token
            for token in text.split():
                if kw in token or token in kw:
                    score += 0.75
        return score

    @classmethod
    def classify_with_confidence(cls, df: pd.DataFrame) -> Tuple[str, float]:
        hdr = cls.headers_text(df)
        body = cls.body_text(df)
        combined = (hdr + " " + body).strip()

        # Weight headers slightly higher than body
        cap_score = cls._score_keywords(hdr, cls.CAPITAL_KEYWORDS) * 1.2 + cls._score_keywords(body, cls.CAPITAL_KEYWORDS)
        dist_score = cls._score_keywords(hdr, cls.DISTRIBUTION_KEYWORDS) * 1.2 + cls._score_keywords(body, cls.DISTRIBUTION_KEYWORDS)
        adj_score = cls._score_keywords(hdr, cls.ADJUSTMENT_KEYWORDS) * 1.2 + cls._score_keywords(body, cls.ADJUSTMENT_KEYWORDS)

        # Phrase bonus when key pairs co-occur in proximity in combined text
        combo_text = combined
        if "capital" in combo_text and "call" in combo_text:
            cap_score += 2.0
        if "return" in combo_text and "capital" in combo_text:
            dist_score += 1.5
        if "fx" in combo_text and "adjust" in combo_text:
            adj_score += 1.5

        scores = {"capital_calls": cap_score, "distributions": dist_score, "adjustments": adj_score}
        best = max(scores, key=scores.get)
        total = sum(scores.values())
        if total <= 0.0:
            return "unknown", 0.0
        confidence = float(scores[best]) / float(total)

        # Low absolute score -> unknown
        if scores[best] < 2.0:
            return "unknown", confidence

        # Heuristic: avoid misclassifying generic date/amount tables
        if "date" in hdr and confidence < 0.35:
            return "unknown", confidence

        return best, confidence

    @classmethod
    def classify(cls, df: pd.DataFrame) -> str:
        name, _ = cls.classify_with_confidence(df)
        return name