"""Save a private KiCad board without synchronizing project variables."""


def _properties(board):
    return {str(k): str(v) for k, v in board.GetProperties().asdict().items()}


def save_private_board(path, board):
    """Write only the candidate .kicad_pcb and return its verified read-back."""
    import pcbnew

    expected = _properties(board)
    # On KiCad 10.0.9 pcbnew.SaveBoard synchronizes a loaded board with its
    # project. This can erase board-only data, including CEC_FAB_PROFILE.
    # The native format writer serializes the BOARD itself and returns void.
    if pcbnew.PCB_IO_KICAD_SEXPR().SaveBoard(str(path), board) is False:
        raise ValueError("KiCad could not save private candidate")
    saved = pcbnew.LoadBoard(str(path))
    if saved is None or _properties(saved) != expected or _properties(board) != expected:
        raise ValueError("KiCad board properties changed while saving private candidate")
    return saved
