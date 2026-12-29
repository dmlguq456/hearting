"""Read, write, mix and filter short mono clips."""
import array
import math
import wave

RATE = 8000


def read(path):
    with wave.open(str(path), "rb") as clip:
        return [value / 32768 for value in array.array("h", clip.readframes(clip.getnframes()))]


def write(path, samples):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(RATE)
        clip.writeframes(array.array("h", [max(-32768, min(32767, round(value * 32768))) for value in samples]).tobytes())


def dot(left, right):
    return sum(map(float.__mul__, left, right))


def mix(target, noise, snr_db=None):
    """target + noise. With `snr_db` the noise gain is set to that SNR; without it both keep their gains."""
    gain = 1.0 if snr_db is None else math.sqrt(dot(target, target) / dot(noise, noise) / 10 ** (snr_db / 10))
    return [one + gain * other for one, other in zip(target, noise)]


def delayed(samples, lag):
    """samples[n - lag], with silence outside the clip."""
    return ([0.0] * lag + samples)[:len(samples)] if lag >= 0 else samples[-lag:] + [0.0] * -lag


def filtered(taps, samples):
    out = [0.0] * len(samples)
    for at, tap in enumerate(taps):
        out = [value + tap * one for value, one in zip(out, delayed(samples, at - len(taps) // 2))]
    return out


def si_sdr(target, estimate):
    scale = dot(target, estimate) / dot(target, target)
    wanted = [scale * value for value in target]
    left = [value - one for value, one in zip(estimate, wanted)]
    return 10 * math.log10(dot(wanted, wanted) / dot(left, left))
