from prompt_toolkit import PromptSession
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.output import create_output
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.utils import get_cwidth


def draft_prompt(preview, size):
    if not preview or size.rows < 3:
        return "You > "
    # Reserve the editor row even when a draft contains long or wide lines.
    available = size.columns - get_cwidth("Draft > ") - 1
    if available <= 0:
        return "You > "
    tail = []
    for char in reversed(" ".join(preview.expandtabs(4).splitlines())):
        available -= get_cwidth(char)
        if available < 0:
            break
        tail.append(char)
    return f"Draft > {''.join(reversed(tail))}\nYou > "


def bindings(controller):
    keys = KeyBindings()

    @keys.add("escape", eager=True)
    def escape(event):
        if controller.task is not None:
            controller.cancel()
        else:
            event.current_buffer.reset()

    @keys.add("c-c")
    def interrupt(event):
        if controller.task is not None:
            controller.cancel()
        elif event.current_buffer.text:
            event.current_buffer.reset()
        else:
            event.app.exit(exception=EOFError())

    return keys


async def chat(controller, *, session=None):
    renderer = controller.renderer
    restore_input = ""
    previous_accept = None
    with patch_stdout():
        try:
            session = session or PromptSession(
                key_bindings=bindings(controller),
                erase_when_done=True,
                output=create_output(),
            )
            renderer.refresh = session.app.invalidate
            previous_accept = session.default_buffer.accept_handler

            def accept(buffer):
                nonlocal restore_input
                keep = previous_accept(buffer)
                text = buffer.text
                if text.strip():
                    renderer.line(f"You > {text}")
                    if controller.submit(text) is False:
                        restore_input = text
                return keep

            session.default_buffer.accept_handler = accept

            def prompt():
                return draft_prompt(renderer.preview, session.app.output.get_size())

            renderer.line("Agent Harness  |  /help for commands")
            controller.command("/model", "")
            if controller.suite:
                controller.command("/permission", "")
            while not controller.exiting:
                try:
                    default, restore_input = restore_input, ""
                    await session.prompt_async(prompt, default=default)
                except EOFError:
                    break
                except KeyboardInterrupt:
                    if controller.task is None:
                        break
                    controller.cancel()
                    continue
        finally:
            if previous_accept is not None:
                session.default_buffer.accept_handler = previous_accept
            renderer.refresh = lambda: None
            await controller.close()
    return 0
