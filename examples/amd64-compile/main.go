package main

import (
	"fmt"
	"runtime"
)

func main() {
	fmt.Printf("amd64-compile example: GOOS=%s GOARCH=%s\n", runtime.GOOS, runtime.GOARCH)
}
