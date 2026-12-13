"""Historical candidates used in the Virtex-7 repair ranking experiment."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Option:
    name: str
    board: Path
    flight: Path | None = None


@dataclass(frozen=True)
class Case:
    name: str
    nets: tuple[str, ...]
    variants: tuple[Option, ...]
    context: Path
    manual: str
    baseline: str


def fixtures(root):
    build = root / "build"
    evidence = root / "artifacts/virtex7-som-routing-closure"
    aux = build / "virtex7-target-margin-20261129"
    pair = build / "virtex7-ddr-pair-cleanup"
    drill = build / "virtex7-rank-drill-finish"

    def module(folder):
        return folder / "module/V7-SOM.kicad_pcb"

    def aux_option(name, title):
        timing = aux / name / "timing/pcie-flight.json"
        return Option(title, module(aux / name), timing if timing.exists() else None)

    aux_first = aux_option("gap-040", "original")
    aux_final = Option("hand-final", module(evidence / "target-margin-candidate"),
                       evidence / "target-margin-candidate/checks/pcie-flight.json")
    aux_common = (aux_option("aux-joined", "joined"), aux_option("aux-phase", "phase-trim"), aux_final)
    ddr_first = evidence / "memory-dual-rank-tangent"
    ddr_final = evidence / "ddr-tangent-and-dqs0"
    rank_final = evidence / "memory-dual-rank-clearance"
    # The archived odt-outer and odt-span files are byte-identical to alt-small.
    rank_names = ("starting-repair", "clearance-rework", "clearance-rework-wide", "alt-small",
                  "alt-wide", "strict-six")

    return (
        Case("aux-rx0", ("AUX_RX0_P", "AUX_RX0_N"),
             (aux_first, aux_option("rx0-biarkan", "short-lattice"), *aux_common),
             aux_final.board.parent, "hand-final", "original"),
        Case("aux-tx3", ("AUX_TX3_SRC_P", "AUX_TX3_SRC_N"),
             (aux_first, aux_option("tx3-final-route", "initial-shortcut"),
              aux_option("tx3-via-safe", "via-safe"), *aux_common),
             aux_final.board.parent, "hand-final", "original"),
        Case("ddr-dqs0", ("DDR_DQS0_P", "DDR_DQS0_N"), (
            Option("original", module(ddr_first), pair / "checks/before-ddr-flight.json"),
            Option("rounded", pair / "stage-rounded.kicad_pcb", pair / "checks/rounded-ddr-flight.json"),
            Option("socket-only", pair / "stage-paired-socket.kicad_pcb", pair / "checks/paired-ddr-flight.json"),
            Option("hand-final", module(ddr_final), ddr_final / "checks/ddr-flight.json"),
        ), module(ddr_final).parent, "hand-final", "original"),
        Case("rank2-escape", ("DDR_CK1_N", "DDR_CK1_P", "DDR_CKE1", "DDR_CS1_N", "DDR_ODT1"), (
            *(Option(n, drill / n / "V7-SOM.kicad_pcb") for n in rank_names),
            Option("hand-final", module(rank_final), rank_final / "checks/ddr-flight.json"),
        ), module(rank_final).parent, "hand-final", "starting-repair"),
    )
