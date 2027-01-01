package libraries

import "testing"

func TestRewriteURLOrders(t *testing.T) {
	u := "https://libraries.minecraft.net/org/lwjgl/lwjgl/3.3.3/lwjgl-3.3.3.jar"
	got := RewriteURL(u)
	if len(got) != 4 {
		t.Fatalf("want 4 candidates, got %v", got)
	}
	if got[0] != BMCLAPI2+"/libraries/org/lwjgl/lwjgl/3.3.3/lwjgl-3.3.3.jar" ||
		got[2] != u || got[3] != ALIYUN+"/org/lwjgl/lwjgl/3.3.3/lwjgl-3.3.3.jar" {
		t.Fatalf("order=%v", got)
	}
	nf := "https://maven.neoforged.net/releases/net/neoforged/loader/21.1.268/loader-21.1.268.jar"
	got2 := RewriteURL(nf)
	if len(got2) != 3 || got2[0] != BMCLAPI2+"/maven/net/neoforged/loader/21.1.268/loader-21.1.268.jar" || got2[2] != nf {
		t.Fatalf("neo order=%v", got2)
	}
	other := "https://example.com/a.jar"
	if got3 := RewriteURL(other); len(got3) != 1 || got3[0] != other {
		t.Fatalf("other=%v", got3)
	}
}
