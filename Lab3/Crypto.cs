using System.Security.Cryptography;
using System.Text;

namespace Lab3;

// Key derivation (PBKDF2-HMAC-SHA256) and authenticated encryption (AES-256-GCM) for private messages.
public sealed class Crypto
{
    private static readonly byte[] Salt = Encoding.UTF8.GetBytes("PR-Lab3-UDP-Chat-v1");
    private const int Iterations = 100_000;
    private const int KeyBytes = 32;     // 256-bit AES key
    private const int NonceBytes = 12;   // 96-bit GCM nonce (never reused: fresh random bytes each time)
    private const int TagBytes = 16;     // 128-bit GCM authentication tag

    private readonly byte[] key;

    public Crypto(string passphrase)
    {
        // Derive a 256-bit key from the passphrase instead of using its raw bytes directly.
        key = Rfc2898DeriveBytes.Pbkdf2(
            Encoding.UTF8.GetBytes(passphrase),
            Salt,
            Iterations,
            HashAlgorithmName.SHA256,
            KeyBytes);
    }

    public (string Nonce, string Cipher, string Tag) Encrypt(string senderName, string plainText)
    {
        byte[] nonce = RandomNumberGenerator.GetBytes(NonceBytes);
        byte[] plain = Encoding.UTF8.GetBytes(plainText);
        byte[] cipher = new byte[plain.Length];
        byte[] tag = new byte[TagBytes];
        byte[] aad = Encoding.UTF8.GetBytes(senderName);   // binds the author's name to the authentication tag

        using AesGcm aes = new AesGcm(key, TagBytes);
        aes.Encrypt(nonce, plain, cipher, tag, aad);

        return (
            Convert.ToBase64String(nonce),
            Convert.ToBase64String(cipher),
            Convert.ToBase64String(tag)
        );
    }

    public bool TryDecrypt(string senderName, string nonceB64, string cipherB64, string tagB64,
                           out string plainText, out string error)
    {
        plainText = "";
        byte[] nonce, cipher, tag;
        try
        {
            nonce = Convert.FromBase64String(nonceB64);
            cipher = Convert.FromBase64String(cipherB64);
            tag = Convert.FromBase64String(tagB64);
        }
        catch (FormatException)
        {
            error = "bad-base64";
            return false;
        }

        if (nonce.Length != NonceBytes || tag.Length != TagBytes)
        {
            error = "bad-crypto-size";
            return false;
        }

        byte[] plain = new byte[cipher.Length];
        byte[] aad = Encoding.UTF8.GetBytes(senderName);

        try
        {
            using AesGcm aes = new AesGcm(key, TagBytes);
            aes.Decrypt(nonce, cipher, tag, plain, aad);
            plainText = Encoding.UTF8.GetString(plain);
            error = "";
            return true;
        }
        catch (CryptographicException)
        {
            // Wrong passphrase, modified ciphertext, modified tag or modified sender name.
            error = "bad-auth-tag";
            return false;
        }
    }
}
