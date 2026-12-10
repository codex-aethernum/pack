import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;

/** A Minecraft status exchange, rather than a TCP-open health check. */
public final class MinecraftStatus {
    private static void writeVarInt(DataOutputStream out, int value) throws IOException {
        do {
            int current = value & 127;
            value >>>= 7;
            out.writeByte(value != 0 ? current | 128 : current);
        } while (value != 0);
    }

    private static int readVarInt(DataInputStream in) throws IOException {
        int value = 0;
        for (int position = 0; position < 35; position += 7) {
            int current = in.readUnsignedByte();
            value |= (current & 127) << position;
            if ((current & 128) == 0) return value;
        }
        throw new IOException("Invalid Minecraft VarInt");
    }

    public static void main(String[] args) throws Exception {
        String host = args.length > 0 ? args[0] : "127.0.0.1";
        int port = args.length > 1 ? Integer.parseInt(args[1]) : 25565;
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(host, port), 3000);
            socket.setSoTimeout(3000);
            DataOutputStream output = new DataOutputStream(socket.getOutputStream());
            ByteArrayOutputStream packet = new ByteArrayOutputStream();
            DataOutputStream handshake = new DataOutputStream(packet);
            writeVarInt(handshake, 0);
            writeVarInt(handshake, -1);
            byte[] address = host.getBytes(StandardCharsets.UTF_8);
            writeVarInt(handshake, address.length);
            handshake.write(address);
            handshake.writeShort(port);
            writeVarInt(handshake, 1);
            writeVarInt(output, packet.size());
            output.write(packet.toByteArray());
            output.write(new byte[] {1, 0});
            output.flush();
            DataInputStream input = new DataInputStream(socket.getInputStream());
            int length = readVarInt(input);
            if (length < 2 || length > 2_097_152) throw new IOException("Invalid status length");
            if (readVarInt(input) != 0) throw new IOException("Unexpected status packet");
            int textLength = readVarInt(input);
            if (textLength < 2 || textLength > length) throw new IOException("Invalid JSON length");
            byte[] text = input.readNBytes(textLength);
            if (text.length != textLength) throw new EOFException("Incomplete Minecraft status");
            String json = new String(text, StandardCharsets.UTF_8);
            if (!json.startsWith("{") || !json.contains("\"version\"") || !json.contains("1.21.1")) {
                throw new IOException("Expected Minecraft 1.21.1 status");
            }
            System.out.println("Minecraft 1.21.1 status exchange succeeded");
        }
    }
}
