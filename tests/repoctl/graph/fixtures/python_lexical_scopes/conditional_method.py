class Service:
    if False:
        def hidden(self):
            return 1

    def caller(self):
        return self.hidden()

class DeletedService:
    def hidden(self):
        return 1

    del hidden

    def caller(self):
        return self.hidden()
