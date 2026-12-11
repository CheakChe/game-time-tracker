"""Антидребезг состояний и классификатор OCR-текста (слой tracker)."""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from .models import normalize_custom_states
from .state import GameState

__all__ = [
    "StateDebouncer",
    "TextStateClassifier",
]

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[,.;:!?…—–]+")
_HAS_PUNCT_RE = re.compile(r"[,.;:!?…—–]")
_LANG_TAG_RE = re.compile(r"\[[a-z]{2}(?:-[a-z]{2})?\]")


class StateDebouncer:
    """Антидребезг состояний: переключает текущее значение только после N подряд одинаковых тиков."""

    def __init__(self, initial: Optional[GameState] = GameState.NOT_RUNNING, required_ticks: int = 2):
        self.current: Optional[GameState] = initial
        self.required_ticks: int = max(1, required_ticks)
        self._candidate: Optional[GameState] = None
        self._has_candidate: bool = False
        self._count: int = 0

    def reset(self, value: Optional[GameState]) -> None:
        self.current = value
        self._candidate = None
        self._has_candidate = False
        self._count = 0

    def update(self, detected: Optional[GameState], immediate: bool = False) -> Optional[GameState]:
        if immediate or self.required_ticks <= 1:
            self.reset(detected)
            return self.current

        if detected == self.current:
            self._candidate = None
            self._has_candidate = False
            self._count = 0
        elif self._has_candidate and detected == self._candidate:
            self._count += 1
            if self._count >= self.required_ticks:
                self.current = self._candidate
                self._candidate = None
                self._has_candidate = False
                self._count = 0
        else:
            self._candidate = detected
            self._has_candidate = True
            self._count = 1

        return self.current


class TextStateClassifier:
    """
    Классифицирует экран по OCR-тексту с учётом весов (strong / weak)
    и нормализации ё -> е.
    """

    PRIORITY = [
        GameState.DEATH,
        GameState.LOADING,
        GameState.PAUSE,
        GameState.MENU,
        GameState.SETTINGS,
        GameState.CUTSCENE,
        GameState.INVENTORY,
        GameState.GAMEPLAY,
    ]

    def __init__(
        self,
        keywords: Dict[str, Dict[str, List[str]]],
        death_enabled: bool = True,
        custom_states: Optional[List[Dict]] = None,
    ):
        self.keywords = keywords
        self.death_enabled = death_enabled
        self.custom_states = normalize_custom_states(custom_states or [])
        self._pattern_cache: Dict[str, Tuple[re.Pattern, bool]] = {}

    @staticmethod
    def _normalize(text: str) -> str:
        return _WS_RE.sub(" ", text.lower().replace("ё", "е")).strip()

    @staticmethod
    def _strip_punct(text: str) -> str:
        return _WS_RE.sub(" ", _PUNCT_RE.sub(" ", text)).strip()

    @classmethod
    def _compile_phrase(cls, phrase: str) -> Optional[Tuple[re.Pattern, bool]]:
        phrase_norm = cls._normalize(phrase)
        if not phrase_norm:
            return None
        pattern = re.compile(r"(?<!\w)" + re.escape(phrase_norm) + r"(?!\w)")
        allow_punct_stripped = _HAS_PUNCT_RE.search(phrase_norm) is None
        return pattern, allow_punct_stripped

    @classmethod
    def _contains_phrase(cls, norm_text: str, phrase: str, clean_text: Optional[str] = None) -> bool:
        compiled = cls._compile_phrase(phrase)
        if compiled is None:
            return False
        pattern, allow_punct_stripped = compiled
        if pattern.search(norm_text) is not None:
            return True
        if allow_punct_stripped:
            txt_clean = cls._strip_punct(norm_text) if clean_text is None else clean_text
            if txt_clean and pattern.search(txt_clean) is not None:
                return True
        return False

    def _contains_phrase_cached(self, norm_text: str, clean_text: str, phrase: str) -> bool:
        entry = self._pattern_cache.get(phrase)
        if entry is None:
            compiled = self._compile_phrase(phrase)
            if compiled is None:
                return False
            self._pattern_cache[phrase] = compiled
            entry = compiled
        pattern, allow_punct_stripped = entry
        if pattern.search(norm_text) is not None:
            return True
        if allow_punct_stripped and clean_text and pattern.search(clean_text) is not None:
            return True
        return False

    @staticmethod
    def _levenshtein_bounded(a: str, b: str, max_dist: int) -> int:
        if a == b:
            return 0
        la, lb = len(a), len(b)
        if abs(la - lb) > max_dist:
            return max_dist + 1
        prev = list(range(lb + 1))
        for i, ca in enumerate(a, 1):
            curr = [i] + [0] * lb
            row_min = i
            for j, cb in enumerate(b, 1):
                cost = 0 if ca == cb else 1
                v = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
                curr[j] = v
                if v < row_min:
                    row_min = v
            if row_min > max_dist:
                return max_dist + 1
            prev = curr
        return prev[lb]

    @classmethod
    def _fuzzy_contains_death_phrase(cls, norm_text: str, phrase: str) -> bool:
        """Нечёткий поиск длинных фраз DEATH (до 1–2 опечаток OCR) на коротких экранах смерти."""
        phrase_norm = cls._strip_punct(cls._normalize(phrase))
        plen = len(phrase_norm)
        if plen < 8:
            return False
        # Убираем служебные теги вида [ru]/[en-us] и пунктуацию; защищаемся от длинных диалогов/записок
        clean_text = cls._strip_punct(_LANG_TAG_RE.sub(" ", norm_text))
        if not clean_text or len(clean_text) > 80:
            return False
        max_dist = 2 if plen >= 10 else 1
        p_tokens = phrase_norm.split()
        t_tokens = clean_text.split()
        n = len(p_tokens)
        if not n or len(t_tokens) < n:
            return False
        # Для коротких фраз (<10 символов, например "you died") требуем точного совпадения числа слов на экране,
        # чтобы победные тексты вроде "YOU DID IT" не матчились по окну "you did"
        if plen < 10 and len(t_tokens) != n:
            return False
        for i in range(len(t_tokens) - n + 1):
            cand = " ".join(t_tokens[i : i + n])
            if abs(len(cand) - plen) > max_dist:
                continue
            if cls._levenshtein_bounded(cand, phrase_norm, max_dist) <= max_dist:
                return True
        return False

    def classify_with_match(self, ocr_text: str) -> Tuple[Optional[GameState | str], Optional[str]]:
        norm = self._normalize(ocr_text)
        if not norm:
            return None, None
        clean = self._strip_punct(norm)

        scores: Dict[GameState | str, int] = {}
        matched_terms: Dict[GameState | str, List[str]] = {}
        inv_idx = self.PRIORITY.index(GameState.INVENTORY)
        order: List[GameState | str] = (
            list(self.PRIORITY[:inv_idx])
            + [cs["name"] for cs in self.custom_states]
            + list(self.PRIORITY[inv_idx:])
        )

        for state in self.PRIORITY:
            if state == GameState.DEATH and not self.death_enabled:
                continue
            rules = self.keywords.get(state.value, {})
            strong_matches = []
            for kw in rules.get("strong", []):
                if self._contains_phrase_cached(norm, clean, kw):
                    strong_matches.append(kw)
                elif state == GameState.DEATH and self._fuzzy_contains_death_phrase(norm, kw):
                    strong_matches.append(f"{kw}~")
            weak_matches = [kw for kw in rules.get("weak", []) if self._contains_phrase_cached(norm, clean, kw)]

            score = len(strong_matches) * 3 + len(weak_matches)
            if score >= 2:
                scores[state] = score
                matched_terms[state] = strong_matches + weak_matches

        for cs in self.custom_states:
            strong_matches = [kw for kw in cs.get("strong", []) if self._contains_phrase_cached(norm, clean, kw)]
            weak_matches = [kw for kw in cs.get("weak", []) if self._contains_phrase_cached(norm, clean, kw)]
            score = len(strong_matches) * 3 + len(weak_matches)
            if score >= 2:
                cname = cs["name"]
                scores[cname] = score
                matched_terms[cname] = strong_matches + weak_matches

        if not scores:
            return None, None

        best_state = max(order, key=lambda s: scores.get(s, -1))
        if scores.get(best_state, 0) < 2:
            return None, None
        return best_state, ", ".join(matched_terms.get(best_state, [])[:3])

    def classify(self, ocr_text: str) -> Optional[GameState]:
        state, _ = self.classify_with_match(ocr_text)
        return state
