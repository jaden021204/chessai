from collections import deque


class BoardStabilizer:
    """Accept a board only when at least 2 of the last 3 processed frames agree."""

    def __init__(self, size=3, required=2):
        self.history = deque(maxlen=size)
        self.required = required

    def update(self, board, capture=None):
        """Add a board; return (board, capture) once stable, otherwise None."""
        self.history.append((board, capture))
        # Prefer the newest matching board.
        for index in range(len(self.history) - 1, -1, -1):
            candidate = self.history[index][0]
            matches = [
                entry for entry in self.history
                if (entry[0] == candidate).all()
            ]
            if len(matches) >= self.required:
                return matches[-1]
        return None

    def clear(self):
        self.history.clear()
