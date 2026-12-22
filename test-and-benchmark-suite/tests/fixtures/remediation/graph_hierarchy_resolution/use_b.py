from b import Base


class ChildB(Base):
    def run(self):
        return self.foo()
