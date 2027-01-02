package update

import "testing"

func TestCompare(t *testing.T) {
	cases := []struct {
		a, b string
		want int
	}{
		{"1.2.45", "1.2.45", 0},
		{"2.0.0", "1.2.45", 1},
		{"2.0.0", "2.0.0", 0},
		{"2.1", "2.0.9", 1},
		// 正式版 > 同一数字的预发布
		{"2.0.0", "2.0.0-dev.065590c.20270102", 1},
		{"2.0.0-dev.065590c.20270102", "2.0.0", -1},
		// 预发布之间按段比较（日期段数值序）
		{"2.0.0-dev.abc.20270103", "2.0.0-dev.abc.20270102", 1},
		{"2.0.0-dev.abc.20270102", "2.0.0-dev.abc.20270102", 0},
		// 构建元数据不参与比较
		{"1.0.4+build", "1.0.4", 0},
	}
	for _, c := range cases {
		if got := Compare(c.a, c.b); got != c.want {
			t.Errorf("Compare(%q, %q) = %d, want %d", c.a, c.b, got, c.want)
		}
	}
	if !IsNewer("2.0.0", "2.0.0-dev.065590c.20270102") {
		t.Error("2.0.0 应该被判定为比 2.0.0-dev.* 新")
	}
	if IsNewer("2.0.0-dev.065590c.20270102", "2.0.0") {
		t.Error("2.0.0-dev 不应比 2.0.0 新")
	}
}
