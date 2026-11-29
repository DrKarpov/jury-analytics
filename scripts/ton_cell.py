"""Small read-only TL-B slice for amounts, addresses and message body binding."""


class CellSlice:
    def __init__(self, cells, cell):
        self.cells = cells
        self.bits = cell['bits']
        self.refs = list(cell['refs'])

    def uint(self, width):
        if width > len(self.bits) or width < 0:
            raise ValueError('truncated cell bits')
        head, self.bits = self.bits[:width], self.bits[width:]
        return int(head or '0', 2)

    def ref(self):
        if not self.refs:
            raise ValueError('truncated cell references')
        return CellSlice(self.cells, self.cells[self.refs.pop(0)])

    def maybe_ref(self):
        return self.ref() if self.uint(1) else None

    def either(self):
        if self.uint(1):
            result = self.ref()
            self.end()
            return result
        return self

    def coins(self):
        return self.uint(8 * self.uint(4))

    def address(self):
        tag = self.uint(2)
        if tag == 0:
            return None
        if tag != 2 or self.uint(1):
            raise ValueError('unsupported message address encoding')
        wc = self.uint(8)
        return f'{wc if wc < 128 else wc - 256}:{self.uint(256):064x}'

    def external_address(self):
        tag = self.uint(2)
        if tag == 1:
            self.uint(self.uint(9))
        elif tag != 0:
            raise ValueError('unsupported external address encoding')

    def end(self):
        if self.bits or self.refs:
            raise ValueError('unexpected trailing cell content')

    def identity(self):
        return self.bits, tuple(self.cells[i]['hash'] for i in self.refs)


def message_body(cells, cell):
    message = CellSlice(cells, cell)
    if message.uint(1) == 0:
        message.uint(3)
        source = message.address()
        destination = message.address()
        value = message.coins()
        if message.maybe_ref() is not None:
            raise ValueError('unsupported extra currencies in settlement')
        message.coins()  # IHR fee or extra_flags, both VarUInteger16
        message.coins()  # forwarding fee
    else:
        if message.uint(1) != 1:
            raise ValueError('unsupported external inbound settlement message')
        source = message.address()
        message.external_address()
        destination = value = None
    message.uint(64)  # creation LT
    message.uint(32)  # creation timestamp
    if message.uint(1):
        if message.uint(1):
            message.ref()
        else:
            if message.uint(1):
                message.uint(5)
            if message.uint(1):
                message.uint(2)
            message.maybe_ref()  # code
            message.maybe_ref()  # data
            message.maybe_ref()  # library dictionary
    return source, destination, value, message.either()
