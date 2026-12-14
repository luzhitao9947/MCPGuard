"""Check bounded object member handling against Python's pairs-preserving JSON parser."""
import json
import math
import subprocess
import sys


def unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result or "\x00" in name:
            raise ValueError(name)
        result[name] = value
    return result


def inputs():
    cases = ['{"a":1,"a":2}', '{"a":1,"\\u0061":2}', '{"a":1,"a\\u0000":2}', '{"value":"a\\u0000b"}',
             '{"\\u0000":null}', '{"\\\\u0000":null}', '{"a":1} {"b":2}', '{"a":"truncated}',
             '{"unicode😀":true,"notes":[":",{"a":"\""}]}', '[]', '[{"a":1},{"a":2}]']
    for suffix in ("x", "界", 'a:b', 'a\"', 'a\\', "\u0000"):
        text = json.dumps({suffix: {"sample": [1, {"notes": ":test"}]}}, ensure_ascii=True)
        cases.extend((text, f'{{"nested": [{text}, {text}]}}',
                      '{' + text[1:-1] + ',' + text[1:-1] + '}'))
    cases.extend('{"n":' + value + '}' for value in
                 ("-9223372036854775808", "-9223372036854775809", "18446744073709551615",
                  "18446744073709551616", "1.2e308", "1.2e309", "-1e999", "0.8e-40", "NaN", "Infinity"))
    return cases


def integer(value):
    result = int(value)
    if not -(2 ** 63) <= result <= 2 ** 64 - 1:
        raise ValueError(value)
    return result


def finite(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(value)
    return result


for wire in inputs():
    try:
        json.loads(wire, object_pairs_hook=unique, parse_int=integer, parse_float=finite, parse_constant=finite)
        expected = True
    except ValueError:
        expected = False
    observed = subprocess.run([sys.argv[1], wire], timeout=4, check=False).returncode
    assert observed == (0 if expected else 2), (wire, observed, expected)
print(f"{len(inputs())} object member cases agreed with independent JSON parsing")
