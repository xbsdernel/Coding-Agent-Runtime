from shop.pricing import TAX_RATE


def total(prices):
    subtotal = sum(prices)
    return subtotal + subtotal * TAX_RATE
