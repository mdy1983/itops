import paramiko, inspect
print("VER", paramiko.__version__)
print("SSHClient.connect:", inspect.signature(paramiko.SSHClient.connect))
print("Transport.connect:", inspect.signature(paramiko.Transport.connect))
