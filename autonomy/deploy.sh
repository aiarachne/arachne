if [[ ! -x "venv/bin/python" ]]; then
    python3 -m venv venv
fi

venv/bin/python -m pip install --upgrade pip uv

# --require-hashes is valuable if you generate hashed locks.
venv/bin/python -m uv pip sync requirements.lock

# Verify that imports use this exact interpreter and environment.
venv/bin/python -m pytest
