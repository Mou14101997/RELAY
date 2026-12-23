class Store:
    def __init__(self):
        self.sessions = {}

    def invalidate(self, token):
        self.sessions.pop(token, None)
