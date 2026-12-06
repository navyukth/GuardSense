"""Create the ADMIN_PASSWORD_HASH value for .env:  python -m tools.hash_password"""
import getpass
import sys

from server.auth import KNOWN_DEFAULT_PASSWORDS, hash_password


def main():
    password = getpass.getpass("New admin password: ")
    if getpass.getpass("Repeat: ") != password:
        sys.exit("Passwords differ.")
    if len(password) < 8 or password in KNOWN_DEFAULT_PASSWORDS:
        sys.exit("Use at least 8 characters and not a well-known default.")
    print("ADMIN_PASSWORD_HASH=" + hash_password(password))


if __name__ == "__main__":
    main()
