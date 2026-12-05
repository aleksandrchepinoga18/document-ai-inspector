"""Synthetic technical references for an opt-in real-embedding smoke test."""

from dataclasses import dataclass
from io import BytesIO

from docx import Document


@dataclass(frozen=True)
class HybridCase:
    title: str
    clause: str
    exact_query: str
    semantic_query: str

    def docx(self) -> bytes:
        document = Document()
        document.add_heading(self.title, level=1)
        document.add_paragraph(self.clause)
        buffer = BytesIO()
        document.save(buffer)
        return buffer.getvalue()


CASES = (
    HybridCase(
        "Sealed enclosure",
        "The enclosure has ingress protection IP67 per IEC 60529. It withstands immersion in water at 1 m for 30 min.",
        "IP67",
        "How deep can the protective housing be submerged without letting water in?",
    ),
    HybridCase(
        "Mechanical assembly",
        "Tighten the M12×1,5 threaded bolt to a torque of 24 N·m with a calibrated wrench.",
        "M12×1,5",
        "What rotational force should the installer apply when fastening the screw?",
    ),
    HybridCase(
        "Electrical input",
        "The A-010/2 controller uses a regulated 24 V DC supply. Input tolerance is ±5%, per ГОСТ 29322-2014.",
        "A-010/2",
        "Which direct-current voltage is required to power the controller?",
    ),
)
