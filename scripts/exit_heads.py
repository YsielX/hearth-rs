"""Load a frozen actor for the offline ExIt comparisons."""

from hearth_env.training.checkpoint import load_checkpoint


def load_actor(path, catalog):
    model, _ = load_checkpoint(path, catalog, strict_pack=True)
    return model.eval()
