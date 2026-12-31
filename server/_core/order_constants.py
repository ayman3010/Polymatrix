"""Shared constants for order execution and future orders."""

# After one side of a market fills, opposing trigger prices are multiplied by this factor.
# 0.7 = reduce by 30%.
TRIGGER_PRICE_REDUCTION_FACTOR = 0.78

HDG_FACTOR = 0.4

# Increase the remaining opposing order size to roughly preserve similar exposure
# after the trigger price is reduced.
# ORDER_SIZE_USDC_INCREASE_FACTOR =  0.9 * TRIGGER_PRICE_REDUCTION_FACTOR / (1 - 0.9 * TRIGGER_PRICE_REDUCTION_FACTOR) * HDG_FACTOR
ORDER_SIZE_USDC_INCREASE_FACTOR = 1
