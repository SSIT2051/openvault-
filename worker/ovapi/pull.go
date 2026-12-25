package ovapi

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"strconv"
)

// SignPull signs a pull link: the hoster that has to fetch the file itself gets
// `/api/public/pull/<id>?e=<expires>&s=<signature>`. It must agree with
// onionvault/links.py byte for byte, because either process may mint the link.
func SignPull(secret string, mediaID int64, expires int64) string {
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte("pull:" + strconv.FormatInt(mediaID, 10) + ":" + strconv.FormatInt(expires, 10)))
	return hex.EncodeToString(mac.Sum(nil))[:40]
}

// VerifyPull checks the expiry and the signature in constant time.
func VerifyPull(secret string, mediaID int64, expires int64, signature string, now int64) bool {
	if expires < now || signature == "" {
		return false
	}
	return hmac.Equal([]byte(SignPull(secret, mediaID, expires)), []byte(signature))
}
