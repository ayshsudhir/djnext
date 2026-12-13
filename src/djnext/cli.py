"""djnext command line.

  djnext site        run djnext (open http://127.0.0.1:7860 in Chrome and paste a SoundCloud profile)
"""
from __future__ import annotations

import typer

app = typer.Typer(add_completion=False, help=__doc__, no_args_is_help=True)


@app.command()
def site(port: int = typer.Option(7860, help="Port"), host: str = typer.Option("127.0.0.1", help="Address to listen on")):
    """Run djnext: paste a SoundCloud profile, get a playlist and put it on a pendrive for Traktor."""
    from .site import sync
    from .site.app import serve

    sync.pull()
    serve(port, host)


@app.callback()
def _main():
    """djnext: the next song, from your SoundCloud likes."""


if __name__ == "__main__":
    app()
