"""Run one installed plugin backend service in a supervised child process."""

import argparse
import hmac
import importlib
import os
import sys

from .backend import BACKEND_TOKEN_ENV, BACKEND_TOKEN_HEADER
from .paths import PluginPaths
from .sdk.context import create_runtime_context


def _load_entry(entry):
    module_name, attribute = entry.split(':', 1)
    module = importlib.import_module(module_name)
    value = getattr(module, attribute, None)
    if not callable(value):
        raise TypeError('service entry is not callable: %s' % entry)
    return value


def _authenticated_app(app, token):
    expected = token.encode('ascii')
    header = BACKEND_TOKEN_HEADER.lower().encode('ascii')

    async def authenticated(scope, receive, send):
        kind = scope['type']
        if kind not in ('http', 'websocket'):
            return await app(scope, receive, send)

        headers = scope['headers']
        values = [value for name, value in headers if name.lower() == header]
        if len(values) == 1 and hmac.compare_digest(values[0], expected):
            # Never expose the host credential to plugin handlers or header echoes.
            public = [(name, value) for name, value in headers if name.lower() != header]
            return await app(dict(scope, headers=public), receive, send)

        if kind == 'websocket' and 'websocket.http.response' not in scope.get('extensions', {}):
            await send({'type': 'websocket.close', 'code': 1008})
            return
        prefix = 'websocket.http' if kind == 'websocket' else 'http'
        await send({
            'type': prefix + '.response.start', 'status': 401,
            'headers': [(b'content-type', b'application/json')],
        })
        await send({'type': prefix + '.response.body', 'body': b'{"error":"unauthorized"}'})

    return authenticated


def main(argv=None):
    # Only standalone development runs omit the supervisor's credential.
    token = os.environ.pop(BACKEND_TOKEN_ENV, None)
    if token == '':
        raise ValueError('empty backend token')
    parser = argparse.ArgumentParser(description='Run an Env plugin backend service')
    parser.add_argument('--entry', required=True)
    parser.add_argument('--env-root', required=True)
    parser.add_argument('--plugin-id', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--permissions', default='')
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, required=True)
    args = parser.parse_args(argv)
    paths = PluginPaths(env_root=args.env_root)
    permissions = [item for item in args.permissions.split(',') if item]
    context = create_runtime_context(
        paths,
        args.plugin_id,
        args.version,
        permissions,
        workspace_root=args.workspace,
    )
    service = _load_entry(args.entry)(context, args.host, args.port)
    app = getattr(service, 'app', service)
    if app is None:
        raise TypeError('service entry returned no ASGI application')
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeError('plugin service requires uvicorn') from exc
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level='warning')
    # Let uvicorn adapt ASGI 2 applications before wrapping the ASGI 3 callable.
    config.load()
    if token is not None:
        config.loaded_app = _authenticated_app(config.loaded_app, token)
    uvicorn.Server(config).run()
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
