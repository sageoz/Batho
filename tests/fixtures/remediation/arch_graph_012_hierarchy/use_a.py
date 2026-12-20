from a import Base


class ChildA(Base):
    def run(self):
        return self.foo()
