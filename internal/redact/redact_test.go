package redact

import (
	"strings"
	"testing"
)

func TestMasksSecrets(t *testing.T) {
	cases := []struct{ in, want string }{
		{"java --accessToken SECRET123 --username 王", "java --accessToken [已隐藏] --username 王"},
		{"run --accessToken=SECRET123 --x", "run --accessToken=[已隐藏] --x"},
		{`{"accessToken": "abc.def", "version": 1}`, `{"accessToken": "[已隐藏]", "version": 1}`},
		{"Authorization: Bearer abc.def==", "Authorization: Bearer [已隐藏]"},
		{"--uuid 1234-5678 --clientToken xyz", "--uuid [已隐藏] --clientToken [已隐藏]"},
	}
	for _, c := range cases {
		if got := Text(c.in); got != c.want {
			t.Errorf("Text(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}

func TestMissingValueNotEaten(t *testing.T) {
	in := "java --accessToken --username bob"
	got := Text(in)
	if got != in {
		t.Fatalf("flag without value must stay intact: %q", got)
	}
	if strings.Contains(got, "[已隐藏]") {
		t.Fatalf("should not mask: %q", got)
	}
}
